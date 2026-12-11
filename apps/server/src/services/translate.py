import logging
from contextlib import aclosing
from dataclasses import dataclass, field

from src.core.config import settings
from src.core.telemetry import traced_completion
from src.domain.ports import ChatModel
from src.services.concurrency import map_bounded
from src.services.openai import ProviderUnavailable, is_systemic
from src.services.prompts import fence, load_prompt, unfence
from src.services.usage import TokenUsage
from src.services.vitepress import reply_budget, split_into_chunks

logger = logging.getLogger(__name__)

TRANSLATE_PROMPT = load_prompt("translate", "v1")


def translate_prompt(
    chunk: str, source_language: str, target_language: str
) -> tuple[str, str]:
    """The system and user messages that ask the LLM to translate `chunk`."""
    return TRANSLATE_PROMPT.render(
        source_language=source_language,
        target_language=target_language,
        document=fence(chunk),
    )


@dataclass
class TranslateResult:
    content: str
    warnings: list[str] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)


class TranslateService:
    def __init__(
        self,
        service: ChatModel,
        model_name: str | None = None,
        temperature: float = 0.6,
    ) -> None:
        self.service = service
        self.model_name = model_name or settings.openai_model
        self.temperature = temperature

    async def translate_chunk(
        self, chunk: str, source_language: str, target_language: str, usage: TokenUsage
    ) -> str | None:
        """Translate one chunk; None when the token limit cut the reply."""
        system, user = translate_prompt(chunk, source_language, target_language)
        response = await traced_completion(
            self.service,
            TRANSLATE_PROMPT.id,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            model=self.model_name,
            temperature=self.temperature,
            max_tokens=reply_budget(chunk),
        )
        spent = response.get("usage") or {}
        usage.add(spent.get("prompt_tokens"), spent.get("completion_tokens"))
        choice = response["choices"][0]
        if choice.get("finish_reason") == "length":
            return None
        return unfence(choice["message"]["content"], chunk)

    async def translate_markdown(
        self,
        content: str,
        source_language: str,
        target_language: str,
    ) -> TranslateResult:
        """Translate the document's chunks, LLM_CONCURRENCY at a time, in order.

        A chunk whose reply the token limit cut, or whose call failed, keeps its
        source text, with a warning, as in formatting: a long translation
        degrades one chunk at a time. A systemic provider error (key, model)
        fails the translation (502) and cancels the pending chunks; so does a
        provider unavailable for every chunk (503).
        """
        if not self.model_name:
            raise ValueError(
                "No model: pass model_name or set OPENAI_MODEL or OPENAI_LLM_MODEL"
            )
        chunks = split_into_chunks(content)
        translated = list(chunks)
        problems: dict[int, str] = {}
        usage = TokenUsage()
        outcomes = map_bounded(
            chunks,
            lambda chunk: self.translate_chunk(
                chunk, source_language, target_language, usage
            ),
            settings.llm_concurrency,
        )
        unavailable: list[ProviderUnavailable] = []
        # aclosing: raising out of the loop cancels the pending calls right away.
        async with aclosing(outcomes):
            async for outcome in outcomes:
                label = f"chunk {outcome.index + 1}/{len(chunks)}"
                error = outcome.error
                if error is not None and is_systemic(error):
                    raise error
                if error is not None:
                    if isinstance(error, ProviderUnavailable):
                        unavailable.append(error)
                    logger.error("Translation failed for %s", label, exc_info=error)
                    problems[outcome.index] = f"Translation failed on {label}"
                elif outcome.value is None:
                    logger.warning(
                        "Translation truncated by the token limit for %s", label
                    )
                    problems[outcome.index] = (
                        f"Translation truncated (token limit) on {label}"
                    )
                else:
                    translated[outcome.index] = outcome.value
        if chunks and len(unavailable) == len(chunks):
            raise unavailable[0]
        warnings = [
            f"{problems[index]}, source text kept" for index in sorted(problems)
        ]
        usage.log("Translation", len(chunks), TRANSLATE_PROMPT.id)
        return TranslateResult(
            content="\n\n".join(translated), warnings=warnings, usage=usage
        )
