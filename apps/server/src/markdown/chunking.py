"""Chunks: the pieces of a document cut to fit one LLM call, and their budgets."""

import math
import re
from collections.abc import Callable

from src.markdown.structure import code_lines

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


def fits_one_call(text: str) -> bool:
    """Whether one call takes the whole of `text`: one chunk's size at most.

    How a step that can map-reduce (summarize, extract) reads "the document
    fits one reply budget": one chunk is what a reply budget is sized for.
    """
    return len(text) <= CHUNK_SIZE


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


def _blank_line_cuts(lines: list[str]) -> tuple[list[int], set[int]]:
    """Blank lines outside fenced code, and those of them before a heading."""
    cuts, before_heading = [], set()
    for i, (line, is_code) in enumerate(zip(lines, code_lines(lines), strict=True)):
        if not is_code and line == "":
            cuts.append(i)
            if i + 1 < len(lines) and HEADING_LINE.match(lines[i + 1]):
                before_heading.add(i)
    return cuts, before_heading


def _pieces(
    texts_before: list[int], start: int, end: int, cuts: list[int]
) -> list[range]:
    """Cut lines[start:end] at `cuts`, never leaving a piece without text.

    `texts_before[i]` counts the lines with text before line i, so checking a
    cut costs nothing however long the document.
    """
    pieces = []
    for cut in cuts:
        if not start <= cut < end:
            continue
        has_text_before = texts_before[cut] > texts_before[start]
        has_text_after = texts_before[end] > texts_before[cut + 1]
        if has_text_before and has_text_after:
            pieces.append(range(start, cut))
            start = cut + 1
    pieces.append(range(start, end))
    return pieces


def split_into_chunks(content: str) -> list[str]:
    """Split a document into the pieces sent to the AI, without overlap.

    Cuts fall on a blank line outside fenced code only: before a heading
    first, between paragraphs when a section is longer than CHUNK_SIZE. A
    fenced block is never cut, even when longer than CHUNK_SIZE. Each cut uses
    up one blank line, so `"\n\n".join(chunks)` gives back the document.
    """
    if not content.strip():
        return []
    lines = content.split("\n")
    cuts, before_heading = _blank_line_cuts(lines)
    texts_before = [0]
    for line in lines:
        texts_before.append(texts_before[-1] + bool(line.strip()))

    def text(piece: range) -> str:
        return "\n".join(lines[piece.start : piece.stop])

    pieces: list[range] = []
    for section in _pieces(texts_before, 0, len(lines), sorted(before_heading)):
        if len(text(section)) <= CHUNK_SIZE:
            pieces.append(section)
        else:
            pieces.extend(_pieces(texts_before, section.start, section.stop, cuts))

    # Pack consecutive pieces while they fit; each piece ends at a cut line.
    chunks: list[range] = []
    for piece in pieces:
        if chunks and len(text(range(chunks[-1].start, piece.stop))) <= CHUNK_SIZE:
            chunks[-1] = range(chunks[-1].start, piece.stop)
        else:
            chunks.append(piece)
    return [text(chunk) for chunk in chunks]
