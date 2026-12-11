"""Chunks: the pieces of a document cut to fit one LLM call, and their budgets."""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from src.domain.document import Block, Document
from src.markdown.structure import code_flags, markdown_blocks

# Size of the pieces sent to the AI, in characters. No overlap: each piece is
# rewritten on its own and the results are joined, so shared text would repeat.
CHUNK_SIZE = 3000
# The reply budget is estimated from the chunk in the same unit, without a
# tokenizer: it must hold for any provider behind OPENAI_BASE_URL. Prose runs
# at about 4 characters per token; 3 leaves room for code and accents. The
# headroom covers what a reply adds (containers, a longer target language).
CHARS_PER_TOKEN = 3
REPLY_HEADROOM = 1000


def reply_budget(chunk: str) -> int:
    """The max_tokens of the reply to one chunk, rewritten or translated.

    Derived from the chunk itself, not from CHUNK_SIZE: a fenced block longer
    than CHUNK_SIZE is never cut, and a fixed cap would truncate its reply.
    """
    return math.ceil(len(chunk) / CHARS_PER_TOKEN) + REPLY_HEADROOM


def fits_one_call(text: str, max_chars: int = CHUNK_SIZE) -> bool:
    """Whether one call takes the whole of `text`: one chunk's size at most.

    How a step that can map-reduce (summarize, extract) reads "the document
    fits one reply budget": one chunk is what a reply budget is sized for.
    """
    return len(text) <= max_chars


def estimate_chunk_tokens(
    chunks: list[str], prompt_of: Callable[[str], tuple[str, str]]
) -> int:
    """The tokens one pass over `chunks` spends at most, calling nothing.

    Per chunk: its rendered prompt (system and user) at CHARS_PER_TOKEN, and
    the reply budget its call asks for, which bounds the reply. A call the
    SDK retries, or a job attempt run again, spends it again.
    """
    total = 0
    for chunk in chunks:
        system, user = prompt_of(chunk)
        total += math.ceil((len(system) + len(user)) / CHARS_PER_TOKEN)
        total += reply_budget(chunk)
    return total


HEADING_LINE = re.compile(r"#{1,6} ")


@dataclass(frozen=True)
class Chunk:
    """A piece of a document cut to fit one LLM call, and where it came from."""

    text: str
    # The pages of its blocks, in order, and the heading path of its first block.
    pages: tuple[int, ...]
    headings: tuple[str, ...]


def rewrite_chunks(blocks: list[Block], max_chars: int) -> list[Chunk]:
    """Cut a document's blocks into chunks to rewrite one by one, then join.

    Cuts fall between blocks only: before a heading first, between the blocks
    of a section longer than `max_chars`. A block is never cut, even longer
    than `max_chars`. `"\n\n".join` of the chunks' text gives back the
    blocks' Markdown.
    """
    texts = [block.to_markdown() for block in blocks]
    if not any(text.strip() for text in texts):
        return []

    def size(start: int, end: int) -> int:
        return len("\n\n".join(texts[start:end]))

    sections: list[range] = []
    for i, text in enumerate(texts):
        if not sections or (HEADING_LINE.match(text) and i > 0):
            sections.append(range(i, i + 1))
        else:
            sections[-1] = range(sections[-1].start, i + 1)
    pieces: list[range] = []
    for section in sections:
        if size(section.start, section.stop) <= max_chars:
            pieces.append(section)
        else:
            pieces.extend(range(i, i + 1) for i in section)
    packed: list[range] = []
    for piece in pieces:
        if packed and size(packed[-1].start, piece.stop) <= max_chars:
            packed[-1] = range(packed[-1].start, piece.stop)
        else:
            packed.append(piece)

    paths: list[tuple[str, ...]] = []
    path: list[tuple[int, str]] = []
    for block in blocks:
        if block.kind == "heading":
            level = block.level or 1
            path = [*(entry for entry in path if entry[0] < level), (level, block.text)]
        paths.append(tuple(title for _, title in path))
    return [
        Chunk(
            text="\n\n".join(texts[piece.start : piece.stop]),
            pages=tuple(
                dict.fromkeys(
                    page
                    for block in blocks[piece.start : piece.stop]
                    if (page := block.page) is not None
                )
            ),
            headings=paths[piece.start],
        )
        for piece in packed
    ]


def split_into_chunks(content: str, max_chars: int = CHUNK_SIZE) -> list[str]:
    """The chunks of a Markdown text to rewrite one by one, as `rewrite_chunks`.

    For the steps that still work on Markdown text rather than on a document.
    """
    return [chunk.text for chunk in rewrite_chunks(markdown_blocks(content), max_chars)]


# The map policy: a heading starts a chunk, a block too long is cut.
# Between blocks, as Document.to_markdown joins them.
SEPARATOR = "\n\n"
# Inside a line too long for a chunk, coarsest first: a sentence end, then a
# space. Past them, the line is cut anywhere. Full stops and marks of languages
# written without spaces (U+3002, U+FF01, U+FF1F) end a sentence on their own.
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[\u3002\uff01\uff1f])")
SPACE = re.compile(r"\s+")
# Start and end of a piece in a text, the separators around it left out.
Span = tuple[int, int]
LineKind = Literal["blank", "code", "table", "text"]


@dataclass(frozen=True)
class _Line:
    start: int
    end: int
    kind: LineKind


def _lines(text: str) -> list[_Line]:
    raw = text.split("\n")
    lines = []
    start = 0
    for line, in_code in zip(raw, code_flags(raw)[0], strict=True):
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
        opened = code_flags(block.to_markdown().split("\n"), opened)[1]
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
