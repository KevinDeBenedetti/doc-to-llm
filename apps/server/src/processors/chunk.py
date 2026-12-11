"""The `chunk` processor: a document cut into chunks by its structure, as data.

For the steps that work on pieces (a map-reduce summary, retrieval,
embeddings). No LLM call. The document passes through unchanged, so a later
step still runs on it; the chunks describe it as it was at this step.
"""

import math
import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.domain.document import Block, Document
from src.domain.ports import Artifact, RunContext, params_of
from src.services.vitepress import CHARS_PER_TOKEN, CHUNK_SIZE

# Between blocks, as Document.to_markdown joins them.
SEPARATOR = "\n\n"
# Inside a line too long for a chunk, coarsest first: a sentence end, then a
# space. Past them, the line is cut anywhere. Full stops and marks of languages
# written without spaces (U+3002, U+FF01, U+FF1F) end a sentence on their own.
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[\u3002\uff01\uff1f])")
SPACE = re.compile(r"\s+")
# A fence line, at any indentation.
FENCE = re.compile(r"\s*(`{3,}|~{3,})")

# Start and end of a piece in a text, the separators around it left out.
Span = tuple[int, int]
LineKind = Literal["blank", "code", "table", "text"]


class ChunkParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # At least 100: a 200,000-character document makes at most a few thousand
    # chunks. At most 100,000: a chunk stays a piece of a document.
    max_chars: Annotated[int, Field(ge=100, le=100_000)] = CHUNK_SIZE


@dataclass(frozen=True)
class _Line:
    start: int
    end: int
    kind: LineKind


def _code_flags(
    lines: list[str], opened: str | None = None
) -> tuple[list[bool], str | None]:
    """Which lines are fenced code, and the fence still open after them.

    As `code_lines`, but a fence counts at any indentation: one under a nested
    list item sits 4 spaces or more in, past the 3 spaces `code_lines` allows.
    """
    flags = []
    for line in lines:
        match = FENCE.match(line)
        if opened is None:
            if match:
                opened = match.group(1)
            flags.append(opened is not None)
            continue
        flags.append(True)
        marker = match.group(1) if match else ""
        if (
            marker[:1] == opened[0]
            and len(marker) >= len(opened)
            and line.strip() == marker
        ):
            opened = None
    return flags, opened


def _lines(text: str) -> list[_Line]:
    raw = text.split("\n")
    lines = []
    start = 0
    for line, in_code in zip(raw, _code_flags(raw)[0], strict=True):
        kind: LineKind
        if in_code:
            kind = "code"
        elif not line.strip():
            kind = "blank"
        elif line.lstrip().startswith("|"):
            kind = "table"
        else:
            kind = "text"
        lines.append(_Line(start, start + len(line), kind))
        start += len(line) + 1
    return lines


def _pack(spans: list[Span], limit: int) -> list[Span]:
    """Join neighbouring spans, with the text between them, while they fit."""
    packed: list[Span] = []
    for start, end in spans:
        if packed and end - packed[-1][0] <= limit:
            packed[-1] = (packed[-1][0], end)
        else:
            packed.append((start, end))
    return packed


def _cut_line(
    text: str, span: Span, limit: int, patterns: tuple[re.Pattern[str], ...]
) -> list[Span]:
    start, end = span
    if end - start <= limit:
        return [span]
    if not patterns:
        return [(at, min(at + limit, end)) for at in range(start, end, limit)]
    parts = []
    position = start
    for match in patterns[0].finditer(text, start, end):
        if match.start() > position:
            parts.append((position, match.start()))
        position = match.end()
    if position < end:
        parts.append((position, end))
    return _pack(
        [
            piece
            for part in parts
            for piece in _cut_line(text, part, limit, patterns[1:])
        ],
        limit,
    )


def cut_spans(text: str, limit: int) -> list[Span]:
    """Where to cut `text` into pieces of at most `limit` characters.

    Cuts at the coarsest boundary that leaves pieces in the limit: blank
    lines, then line breaks, then sentence ends, then spaces, then anywhere.
    Fenced code and tables are never cut: a run of their lines longer than
    `limit` stays one piece. The separators cut at belong to no piece.
    """
    if len(text) <= limit:
        return [(0, len(text))]
    spans: list[Span] = []
    paragraph: list[_Line] = []
    for line in [*_lines(text), _Line(len(text), len(text), "blank")]:
        if line.kind != "blank":
            paragraph.append(line)
            continue
        if not paragraph:
            continue
        if paragraph[-1].end - paragraph[0].start <= limit:
            spans.append((paragraph[0].start, paragraph[-1].end))
        else:
            spans += _cut_paragraph(text, paragraph, limit)
        paragraph = []
    return _pack(spans, limit)


def _cut_paragraph(text: str, lines: list[_Line], limit: int) -> list[Span]:
    """A paragraph's lines, each run of code or table lines kept as one."""
    units: list[tuple[Span, LineKind]] = []
    for line in lines:
        if units and line.kind in ("code", "table") and units[-1][1] == line.kind:
            units[-1] = ((units[-1][0][0], line.end), line.kind)
        else:
            units.append(((line.start, line.end), line.kind))
    spans = []
    for span, kind in units:
        if kind == "text":
            spans += _cut_line(text, span, limit, (SENTENCE_END, SPACE))
        else:
            spans.append(span)
    return spans


@dataclass
class _Chunk:
    start: int
    end: int
    headings: list[str]
    only_headings: bool = True
    pages: set[int] = field(default_factory=set)


def _fence_groups(blocks: list[Block]) -> list[list[Block]]:
    """The blocks, those inside a fence another one opened joined to it.

    A fence the Markdown extractor does not see (indented 4 spaces or more)
    can hold a blank line, where the extractor cuts it into several blocks.
    """
    groups: list[list[Block]] = []
    opened: str | None = None
    for block in blocks:
        if opened is None:
            groups.append([block])
        else:
            groups[-1].append(block)
        opened = _code_flags(block.to_markdown().split("\n"), opened)[1]
    return groups


def chunk_document(
    doc: Document, max_chars: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The document's chunks, and a warning for each one over `max_chars`.

    A heading starts a chunk, unless the chunk holds only headings so far;
    blocks join a chunk while it stays within `max_chars`. A block too long
    for one chunk is cut (`cut_spans`); after a heading, its first piece fills
    the heading's chunk. Only one fenced code block or table, never cut, can
    pass `max_chars`. A chunk's text is part of `doc.to_markdown()`;
    `headings` is the heading path of its section, `pages` its blocks' pages.
    """
    text = doc.to_markdown()
    chunks: list[_Chunk] = []
    path: list[tuple[int, str]] = []
    start = 0
    for group in _fence_groups(doc.blocks):
        block = group[0]
        markdown = SEPARATOR.join(member.to_markdown() for member in group)
        pages = {member.page for member in group if member.page is not None}
        if block.kind == "heading":
            level = block.level or 1
            path = [*(entry for entry in path if entry[0] < level), (level, block.text)]
        for number, (piece_start, piece_end) in enumerate(
            _block_pieces(markdown, start, chunks, max_chars)
        ):
            begin, end = start + piece_start, start + piece_end
            piece = text[begin:end]
            if not piece.strip():
                continue
            heading = block.kind == "heading" and number == 0
            current = chunks[-1] if chunks else None
            if (
                current is None
                or (heading and not current.only_headings)
                or end - current.start > max_chars
            ):
                current = _Chunk(begin, end, [])
                chunks.append(current)
            if current.only_headings:
                current.headings = [title for _, title in path]
            current.end = end
            current.only_headings &= heading and "\n" not in piece.strip()
            current.pages |= pages
        start += len(markdown) + len(SEPARATOR)

    results = []
    warnings = []
    for index, chunk in enumerate(chunks):
        chunk_text = text[chunk.start : chunk.end]
        if len(chunk_text) > max_chars:
            warnings.append(
                f"Chunk {index} has {len(chunk_text)} characters, over max_chars "
                f"({max_chars}): fenced code and tables are never cut"
            )
        results.append(
            {
                "index": index,
                "text": chunk_text,
                "chars": len(chunk_text),
                "tokens_estimate": math.ceil(len(chunk_text) / CHARS_PER_TOKEN),
                "headings": chunk.headings,
                "pages": sorted(chunk.pages),
            }
        )
    return results, warnings


def _block_pieces(
    markdown: str, start: int, chunks: list[_Chunk], max_chars: int
) -> list[Span]:
    """A block's pieces; the first one sized to fill a chunk of headings."""
    if len(markdown) <= max_chars:
        return [(0, len(markdown))]
    limit = max_chars
    if chunks and chunks[-1].only_headings:
        room = max_chars - (start - chunks[-1].start)
        # Less room than that: the heading's chunk is left as it is.
        if room >= max_chars // 2:
            limit = room
    pieces = cut_spans(markdown, limit)
    if limit == max_chars or len(pieces) < 2:
        return pieces
    rest = pieces[1][0]
    return [
        pieces[0],
        *((rest + a, rest + b) for a, b in cut_spans(markdown[rest:], max_chars)),
    ]


class Chunk:
    name = "chunk"
    params_model = ChunkParams

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, ChunkParams)
        chunks, warnings = chunk_document(doc, params.max_chars)
        return Artifact(document=doc, data={"chunks": chunks}, warnings=warnings)
