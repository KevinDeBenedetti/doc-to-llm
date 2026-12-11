"""The `summarize` processor: a summary in one of three styles, citing its sources.

A document of at most CHUNK_SIZE characters is summarized in one call: that
is the reading of "fits one reply budget", since one chunk is what a reply
budget is sized for (`fits_one_call`). A longer one is map-reduced: one call
per chunk the `chunk` step would cut, LLM_CONCURRENCY at a time, then one call that
merges the partial summaries. Each call is told which pages and sections its
text has; a point citing others loses that citation, with a warning.
"""

import json
from contextlib import aclosing
from dataclasses import asdict, dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.core.config import settings
from src.domain.document import Document
from src.domain.ports import Artifact, ChatModel, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.extractors.markup import escape
from src.markdown.chunking import (
    CHARS_PER_TOKEN,
    CHUNK_SIZE,
    fits_one_call,
    reply_budget,
)
from src.markdown.structure import code_flags
from src.processors.chunk import chunk_document
from src.schemas.translate import LanguageCode
from src.services.concurrency import map_bounded
from src.services.prompts import fence, load_prompt
from src.services.structured import ask_for_json, json_call_tokens, parse_reply
from src.services.usage import TokenUsage

SUMMARIZE_PROMPT = load_prompt("summarize", "v1")

Style = Literal["tldr", "key_points", "executive"]

STYLE_RULES: dict[Style, str] = {
    "tldr": 'one short paragraph saying what the document is and its main point; "points" is an empty list.',
    "key_points": "a one-sentence summary, then the key points of the document, one fact each.",
    "executive": "a paragraph for a decision maker: the context, what the document finds or proposes, and what follows from it; then the points that support it.",
}
# The default of `max_words`, by style.
STYLE_WORDS: dict[Style, int] = {"tldr": 60, "key_points": 200, "executive": 400}


class SummarizeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style: Style
    # BCP 47 code of the summary's language.
    language: LanguageCode = "en"
    # The style's default when unset.
    max_words: Annotated[int, Field(ge=20, le=2000)] | None = None

    @property
    def words(self) -> int:
        return self.max_words or STYLE_WORDS[self.style]


class SummaryPoint(BaseModel):
    text: Annotated[str, Field(min_length=1)]
    pages: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    sections: list[str] = Field(default_factory=list)


class SummaryReply(BaseModel):
    """The JSON a summarizing call replies with, and the step's `data["summary"]`."""

    summary: Annotated[str, Field(min_length=1)]
    points: list[SummaryPoint]


@dataclass(frozen=True)
class _Part:
    """Text one call summarizes, with the pages and sections it may cite."""

    text: str
    pages: list[int]
    sections: list[str]


def _parts(doc: Document) -> list[_Part]:
    """The document cut as `chunk` cuts it, each chunk with its citations.

    A chunk's sections: its heading path, then the headings inside it,
    outside fenced code (a heading in a Markdown example is not one).
    """
    headings = [block for block in doc.blocks if block.kind == "heading"]
    chunks, _ = chunk_document(doc, CHUNK_SIZE)
    parts = []
    for chunk in chunks:
        raw = chunk["text"].split("\n")
        lines = {
            line.strip()
            for line, code in zip(raw, code_flags(raw)[0], strict=True)
            if not code
        }
        inside = [h.text for h in headings if h.to_markdown().strip() in lines]
        sections = list(dict.fromkeys([*chunk["headings"], *inside]))
        parts.append(_Part(chunk["text"], chunk["pages"], sections))
    return parts


def _whole(doc: Document, parts: list[_Part]) -> _Part:
    """The whole document as one part: every page and section it has."""
    pages = sorted({page for part in parts for page in part.pages})
    sections = list(dict.fromkeys(s for part in parts for s in part.sections))
    return _Part(doc.to_markdown(), pages, sections)


def summarize_prompt(
    stage: Literal["summarize", "merge"],
    text: str,
    part: _Part,
    params: SummarizeParams,
) -> tuple[str, str]:
    """The system and user messages that ask for the summary of `text`."""
    return SUMMARIZE_PROMPT.render(
        stage=stage,
        style_rule=STYLE_RULES[params.style],
        language=params.language,
        max_words=str(params.words),
        pages=", ".join(map(str, part.pages)) or "none",
        sections=json.dumps(part.sections, ensure_ascii=False)
        if part.sections
        else "none",
        document=fence(text),
    )


def _cited(
    reply: SummaryReply, part: _Part, style: Style, label: str
) -> tuple[SummaryReply, list[str]]:
    """The reply with only the citations `part` has, and a warning per other one.

    A section matches whatever its case. A `tldr` keeps no points.
    """
    if style == "tldr":
        return SummaryReply(summary=reply.summary, points=[]), []
    sections = {section.casefold(): section for section in part.sections}
    warnings = []
    points = []
    for number, point in enumerate(reply.points, start=1):
        pages = []
        for page in point.pages:
            if page in part.pages:
                pages.append(page)
            else:
                warnings.append(
                    f"{label} {number} cites page {page}, which the source does "
                    "not have: dropped"
                )
        kept = []
        for section in point.sections:
            if section.casefold() in sections:
                kept.append(sections[section.casefold()])
            else:
                warnings.append(
                    f"{label} {number} cites section {section!r}, which the "
                    "source does not have: dropped"
                )
        if not pages and not kept:
            warnings.append(f"{label} {number} cites nothing in the source")
        points.append(SummaryPoint(text=point.text, pages=pages, sections=kept))
    return SummaryReply(summary=reply.summary, points=points), warnings


def summary_markdown(reply: SummaryReply) -> str:
    """The summary, then its points as a list, each with its citations.

    The model's text is escaped: it reads as written, never as headings or
    list items. A point stays on one line.
    """
    lines = []
    for point in reply.points:
        cites = []
        if point.pages:
            cites.append("p. " + ", ".join(map(str, point.pages)))
        if point.sections:
            cites.append(", ".join(f"§ {section}" for section in point.sections))
        text = escape(" ".join(point.text.split()))
        lines.append(f"- {text}" + (f" ({'; '.join(cites)})" if cites else ""))
    summary = escape(reply.summary.strip())
    return "\n\n".join([summary, *(["\n".join(lines)] if lines else [])])


def _merge_text(partials: list[SummaryReply]) -> str:
    return "\n\n".join(
        f"Part {number}/{len(partials)}:\n"
        + json.dumps(partial.model_dump(), ensure_ascii=False)
        for number, partial in enumerate(partials, start=1)
    )


async def _ask(
    llm: ChatModel,
    stage: Literal["summarize", "merge"],
    text: str,
    part: _Part,
    params: SummarizeParams,
    usage: TokenUsage,
) -> SummaryReply:
    system, user = summarize_prompt(stage, text, part, params)
    return await ask_for_json(
        llm,
        SUMMARIZE_PROMPT.id,
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        lambda content: parse_reply(content, SummaryReply),
        usage,
        temperature=0.3,
        max_tokens=reply_budget(text),
    )


async def summarize_document(
    llm: ChatModel, doc: Document, params: SummarizeParams
) -> tuple[SummaryReply, list[str], TokenUsage]:
    """The checked summary of `doc`, its warnings and the tokens spent.

    A chunk whose call fails, or whose reply is invalid twice, fails the
    summary: without it the summary would leave part of the document out.
    """
    usage = TokenUsage()
    parts = _parts(doc)
    whole = _whole(doc, parts)
    if fits_one_call(doc.to_markdown()):
        reply = await _ask(llm, "summarize", whole.text, whole, params, usage)
        usage.log("Summary", 1, SUMMARIZE_PROMPT.id)
        summary, dropped = _cited(reply, whole, params.style, "Summary point")
        return summary, dropped, usage

    partials: list[SummaryReply | None] = [None] * len(parts)
    warnings: list[str] = []
    outcomes = map_bounded(
        parts,
        lambda part: _ask(llm, "summarize", part.text, part, params, usage),
        settings.llm_concurrency,
    )
    # aclosing: raising out of the loop cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            if outcome.error is not None:
                raise outcome.error
            if outcome.value is not None:
                label = f"Part {outcome.index + 1}/{len(parts)}, point"
                partials[outcome.index], dropped = _cited(
                    outcome.value, parts[outcome.index], params.style, label
                )
                warnings += dropped
    summaries = [partial for partial in partials if partial is not None]
    reply = await _ask(llm, "merge", _merge_text(summaries), whole, params, usage)
    usage.log("Summary", len(parts) + 1, SUMMARIZE_PROMPT.id)
    summary, dropped = _cited(reply, whole, params.style, "Summary point")
    return summary, warnings + dropped, usage


class Summarize:
    name = "summarize"
    params_model = SummarizeParams

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The tokens one run on `doc` spends at most, asking again included.

        Per call: its prompt and reply budget, twice (ASKS), and the first
        reply and the error sent back with the second ask. The merge's input
        is not known before the parts are summarized: it is estimated as the
        parts' reply budgets, at CHARS_PER_TOKEN, so this one is approximate.
        """
        params = params_of(params, SummarizeParams)
        parts = _parts(doc)
        whole = _whole(doc, parts)

        def call(stage: Literal["summarize", "merge"], text: str, budget: int) -> int:
            system, user = summarize_prompt(stage, text, whole, params)
            return json_call_tokens(system, user, budget)

        if fits_one_call(doc.to_markdown()):
            return call("summarize", whole.text, reply_budget(whole.text))
        total = sum(
            call("summarize", part.text, reply_budget(part.text)) for part in parts
        )
        merged = sum(reply_budget(part.text) for part in parts)
        # The merge's text, at most its parts' replies, as characters.
        stand_in = "x" * (merged * CHARS_PER_TOKEN)
        return total + call("merge", stand_in, reply_budget(stand_in))

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, SummarizeParams)
        summary, warnings, usage = await summarize_document(ctx.llm, doc, params)
        return Artifact(
            document=markdown_document(summary_markdown(summary), doc.source),
            warnings=warnings,
            usage=asdict(usage),
            data={
                "summary": summary.model_dump(),
                "prompt": SUMMARIZE_PROMPT.id,
                "model": settings.openai_model,
            },
        )
