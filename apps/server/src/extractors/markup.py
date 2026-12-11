"""Text extracted from a binary format, written as Markdown that reads as it."""

import re
from collections.abc import Sequence

# Characters Markdown or HTML would read as syntax, anywhere in a line.
SYNTAX = re.compile(r"([\\`*_\[\]<>|#])")
# A start of line Markdown would read as a list, a quote, a rule or a
# heading's underline, on every line of the text.
BLOCK_START = re.compile(
    r"^(\s*)([-+=>]|\d+[.)]|[-=]{2,}(?=\s*$))(?=\s|$)", re.MULTILINE
)


def escape(text: str) -> str:
    """`text` as Markdown that renders it as it reads."""
    return BLOCK_START.sub(r"\1\\\2", SYNTAX.sub(r"\\\1", text))


def markdown_table(rows: Sequence[Sequence[str | None]]) -> str:
    """Rows of cells as a Markdown table, the first row its header."""

    def row(cells: Sequence[str | None]) -> str:
        texts = [escape(" ".join((cell or "").split())) for cell in cells]
        return "| " + " | ".join(texts) + " |"

    header, *body = rows
    rule = "| " + " | ".join("---" for _ in header) + " |"
    return "\n".join([row(header), rule, *(row(cells) for cells in body)])
