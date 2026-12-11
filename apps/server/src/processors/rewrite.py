"""The `rewrite` processor: the document for a tone, an audience and a length.

Chunk by chunk, as `translate` works. A chunk whose reply changes its code
blocks or its headings' number or levels keeps its source text, with a warning: a rewrite may
reword, never restructure. `data["diff"]` is the unified diff of the
document's Markdown, before and after.
"""

import difflib
import logging
import math
import re
import textwrap
from contextlib import aclosing
from dataclasses import asdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.core.config import settings
from src.core.telemetry import traced_completion
from src.domain.document import Document
from src.domain.ports import Artifact, ChatModel, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.processors.chunk import _code_flags
from src.schemas.translate import LanguageCode
from src.services.concurrency import map_bounded
from src.services.openai import ProviderUnavailable, is_systemic
from src.services.prompts import fence, load_prompt, unfence
from src.services.usage import TokenUsage
from src.services.vitepress import (
    CHARS_PER_TOKEN,
    estimate_chunk_tokens,
    reply_budget,
    split_into_chunks,
)

logger = logging.getLogger(__name__)

REWRITE_PROMPT = load_prompt("rewrite", "v1")

Tone = Literal["formal", "plain", "marketing"]
Length = Literal["shorter", "same", "longer"]

TONE_RULES: dict[Tone, str] = {
    "formal": "formal: precise, impersonal, complete sentences, no slang.",
    "plain": "plain: short sentences and common words, one idea per sentence.",
    "marketing": "marketing: engaging and benefit-led, without inventing facts.",
}
LENGTH_RULES: dict[Length, str] = {
    "shorter": "shorter: about half as long, keeping every fact a reader needs.",
    "same": "the same: about as long as it is.",
    "longer": "longer: up to twice as long, explaining what a reader may not know, without inventing facts.",
}
# A heading line: up to 3 spaces in, or opening a list item.
ATX_HEADING = re.compile(r"^(?: {0,3}|\s*(?:[-*+]|\d+[.)])\s+)(#{1,6})(?:\s|$)")
# The line under a setext heading.
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)\s*$")
FENCE_LINE = re.compile(r"^\s*(?:`{3,}|~{3,})")
# Some freedom of wording, less than a translation (0.6).
TEMPERATURE = 0.5


class RewriteParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tone: Tone
    # Who reads it, in the caller's words: fenced as data in the prompt.
    audience: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    length: Length = "same"
    # BCP 47 code of the document's language, which the rewrite keeps.
    language: LanguageCode


def rewrite_prompt(chunk: str, params: RewriteParams) -> tuple[str, str]:
    """The system and user messages that ask the LLM to rewrite `chunk`."""
    return REWRITE_PROMPT.render(
        language=params.language,
        tone_rule=TONE_RULES[params.tone],
        length_rule=LENGTH_RULES[params.length],
        audience=fence(params.audience, "audience") if params.audience else "",
        document=fence(chunk),
    )


def rewrite_budget(chunk: str, length: Length) -> int:
    """The reply budget of one chunk, plus the chunk's tokens again for `longer`."""
    extra = math.ceil(len(chunk) / CHARS_PER_TOKEN) if length == "longer" else 0
    return reply_budget(chunk) + extra


def _code_blocks(lines: list[str], code: list[bool]) -> list[str]:
    """Each fenced code block's content: no fence lines, indentation or trailing spaces.

    So a fence the reply re-indents into a list, or writes with `~~~`, is
    still the same block.
    """
    blocks: list[list[str]] = []
    for index, line in enumerate(lines):
        if not code[index]:
            continue
        if index == 0 or not code[index - 1]:
            blocks.append([])
        blocks[-1].append(line)
    contents = []
    for block in blocks:
        body = "\n".join(line.rstrip() for line in block if not FENCE_LINE.match(line))
        contents.append(textwrap.dedent(body).strip("\n"))
    return contents


def _heading_levels(lines: list[str], code: list[bool]) -> list[int]:
    """The level of each heading outside code, in order: ATX (indented up to 3
    spaces, or opening a list item) and setext."""
    levels = []
    for index, line in enumerate(lines):
        if code[index]:
            continue
        if atx := ATX_HEADING.match(line):
            levels.append(len(atx.group(1)))
        elif (
            SETEXT_UNDERLINE.match(line)
            and index > 0
            and not code[index - 1]
            and lines[index - 1].strip()
            and not ATX_HEADING.match(lines[index - 1])
        ):
            levels.append(1 if line.strip().startswith("=") else 2)
    return levels


def structure_problem(before: str, after: str) -> str | None:
    """What the rewrite broke: its code blocks, or its headings' number or levels.

    Headings may be reworded; code blocks may not change at all.
    """
    old, new = before.split("\n"), after.split("\n")
    old_code, new_code = _code_flags(old)[0], _code_flags(new)[0]
    code_before, code_after = _code_blocks(old, old_code), _code_blocks(new, new_code)
    if len(code_after) != len(code_before):
        return "added or removed a code block"
    if code_after != code_before:
        return "changed a code block"
    if _heading_levels(new, new_code) != _heading_levels(old, old_code):
        return "changed the headings (their number or levels)"
    return None


async def _rewrite_chunk(
    llm: ChatModel, chunk: str, params: RewriteParams, usage: TokenUsage
) -> str | None:
    """The rewritten chunk; None when the token limit cut the reply."""
    system, user = rewrite_prompt(chunk, params)
    response = await traced_completion(
        llm,
        REWRITE_PROMPT.id,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=TEMPERATURE,
        max_tokens=rewrite_budget(chunk, params.length),
    )
    spent = response.get("usage") or {}
    usage.add(spent.get("prompt_tokens"), spent.get("completion_tokens"))
    choice = response["choices"][0]
    if choice.get("finish_reason") == "length":
        return None
    return unfence(choice["message"]["content"] or "", chunk)


async def rewrite_markdown(
    llm: ChatModel, content: str, params: RewriteParams
) -> tuple[str, list[str], TokenUsage]:
    """The rewritten Markdown, its warnings and the tokens spent.

    As `translate_markdown`: a chunk cut by the token limit, whose call
    failed or whose reply broke its structure keeps its source text, with a
    warning; a systemic provider error, or the provider unavailable for every
    chunk, fails the step.
    """
    chunks = split_into_chunks(content)
    rewritten = list(chunks)
    problems: dict[int, str] = {}
    usage = TokenUsage()
    unavailable: list[ProviderUnavailable] = []
    outcomes = map_bounded(
        chunks,
        lambda chunk: _rewrite_chunk(llm, chunk, params, usage),
        settings.llm_concurrency,
    )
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
                logger.error("Rewrite failed for %s", label, exc_info=error)
                problems[outcome.index] = f"Rewrite failed on {label}"
            elif outcome.value is None:
                logger.warning("Rewrite truncated by the token limit for %s", label)
                problems[outcome.index] = f"Rewrite truncated (token limit) on {label}"
            elif problem := structure_problem(chunks[outcome.index], outcome.value):
                problems[outcome.index] = f"Rewrite {problem} on {label}"
            else:
                rewritten[outcome.index] = outcome.value
    if chunks and len(unavailable) == len(chunks):
        raise unavailable[0]
    usage.log("Rewrite", len(chunks), REWRITE_PROMPT.id)
    warnings = [f"{problems[i]}, source text kept" for i in sorted(problems)]
    return "\n\n".join(rewritten), warnings, usage


def unified_diff(before: str, after: str) -> str:
    """The changed lines of `after` against `before`, with 3 lines of context."""
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile="before",
            tofile="after",
        )
    )


class Rewrite:
    name = "rewrite"
    params_model = RewriteParams

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The most one run on `doc` spends: each chunk's prompt and reply."""
        params = params_of(params, RewriteParams)
        chunks = split_into_chunks(doc.to_markdown())
        extra = sum(
            rewrite_budget(chunk, params.length) - reply_budget(chunk)
            for chunk in chunks
        )
        return extra + estimate_chunk_tokens(
            chunks, lambda chunk: rewrite_prompt(chunk, params)
        )

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, RewriteParams)
        before = doc.to_markdown()
        after, warnings, usage = await rewrite_markdown(ctx.llm, before, params)
        rewritten = markdown_document(after, doc.source)
        return Artifact(
            document=rewritten,
            warnings=warnings,
            usage=asdict(usage),
            data={
                "diff": unified_diff(before, rewritten.to_markdown()),
                "prompt": REWRITE_PROMPT.id,
                "model": settings.openai_model,
            },
        )
