"""The structure of a Markdown text: line endings, fenced code and blocks.

Imports nothing from the rest of the server but the domain, so an extractor
reading Markdown loads no LLM SDK, web framework or telemetry.
"""

import re

from src.domain.document import Block, BlockKind


def normalize_newlines(content: str) -> str:
    """CRLF and CR line endings become LF: blocks and chunks split at blank lines."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


# A fence line, at any indentation.
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def code_flags(
    lines: list[str], opened: str | None = None
) -> tuple[list[bool], str | None]:
    """Which lines are fenced code, and the fence still open after them.

    A fence counts at any indentation: one under a nested list item sits 4
    spaces or more in. A fence closes only on the character that opened it, at
    least as many times and with nothing else on the line: a ``` example
    inside a ~~~ or ```` block stays code.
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


def code_lines(lines: list[str]) -> list[bool]:
    """Which lines belong to fenced code, their fence lines included."""
    return code_flags(lines)[0]


HEADING = re.compile(r"^(#{1,6})\s+")
LIST_ITEM = re.compile(r"^([-*+]|\d+[.)])\s")


def heading(line: str) -> tuple[int, str] | None:
    """The level and title of an ATX heading line, or None for another line.

    The closing `#`s and the whitespace around them are not part of the title.
    Stripped as strings, not by a regex: one that backtracks over trailing
    whitespace takes cubic time on a long line.
    """
    match = HEADING.match(line)
    if match is None:
        return None
    return len(match.group(1)), line[match.end() :].rstrip().rstrip("#").rstrip()


def _kind(first: str) -> tuple[BlockKind, int | None]:
    line = first.lstrip(" ")
    if found := heading(line):
        return "heading", found[0]
    if line.startswith(("```", "~~~")):
        return "code", None
    if LIST_ITEM.match(line):
        return "list", None
    if line.startswith("|"):
        return "table", None
    if line.startswith("$$"):
        return "formula", None
    if line.startswith("!["):
        return "image", None
    return "paragraph", None


def markdown_blocks(text: str) -> list[Block]:
    """Cut at blank lines outside fenced code, before a non-blank line.

    Each cut uses up one blank line and other blank lines stay in the blocks,
    so `"\\n\\n".join` of the blocks' Markdown gives back `text` exactly.
    """
    if not text:
        return []
    lines = text.split("\n")
    in_code = code_lines(lines)
    groups: list[list[str]] = [[]]
    for i, line in enumerate(lines):
        cut = (
            line == ""
            and not in_code[i]
            and i + 1 < len(lines)
            and lines[i + 1].strip() != ""
            and any(part.strip() for part in groups[-1])
        )
        if cut:
            groups.append([])
        else:
            groups[-1].append(line)
    blocks = []
    for group in groups:
        markdown = "\n".join(group)
        first = next((line for line in group if line.strip()), "")
        kind, level = _kind(first)
        title = heading(first.lstrip(" "))
        plain = title[1] if kind == "heading" and title else markdown.strip()
        blocks.append(Block(kind=kind, text=plain, level=level, markdown=markdown))
    return blocks
