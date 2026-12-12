"""The `translate` processor: the LLM translates the document chunk by chunk."""

from dataclasses import asdict

from pydantic import BaseModel, field_validator

from src.core.config import settings
from src.domain.document import Document
from src.domain.ports import Artifact, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.markdown.chunking import estimate_chunk_tokens, split_into_chunks
from src.schemas.translate import LanguageCode
from src.services.translate import (
    TRANSLATE_PROMPT,
    TranslateService,
    translate_prompt,
)


class TranslateParams(BaseModel):
    source_language: LanguageCode
    target_language: LanguageCode
    # Defaults to the configured model (OPENAI_MODEL or OPENAI_LLM_MODEL).
    model_name: str | None = None

    @field_validator("model_name")
    @classmethod
    def _allowed_model(cls, value: str | None) -> str | None:
        """Only the models a translation request may pick: cost stays bounded."""
        if value is not None and value not in settings.selectable_models:
            raise ValueError(
                f"model_name {value!r} is not allowed; pick one of ALLOWED_MODELS"
            )
        return value


class Translate:
    name = "translate"
    params_model = TranslateParams

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The most one run on `doc` spends: each chunk's prompt and reply."""
        params = params_of(params, TranslateParams)
        return estimate_chunk_tokens(
            split_into_chunks(doc.to_markdown()),
            lambda chunk: translate_prompt(
                chunk, params.source_language, params.target_language
            ),
        )

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, TranslateParams)
        service = TranslateService(
            ctx.llm, model_name=params.model_name, concurrency=ctx.llm_concurrency
        )
        result = await service.translate_markdown(
            doc.to_markdown(), params.source_language, params.target_language
        )
        return Artifact(
            document=markdown_document(result.content, doc.source),
            warnings=result.warnings,
            usage=asdict(result.usage),
            data={"prompt": TRANSLATE_PROMPT.id, "model": service.model_name},
        )
