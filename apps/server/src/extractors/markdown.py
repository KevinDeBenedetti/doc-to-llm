"""The `markdown` extractor: Markdown text into blocks that render back as is."""

import hashlib
import re
from typing import BinaryIO

from src.domain.document import Block, BlockKind, Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.services.vitepress import code_lines

MIME_TYPE = "text/markdown"
HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")
LIST_ITEM = re.compile(r"([-*+]|\d+[.)])\s")


def normalize_newlines(content: str) -> str:
    """CRLF and CR line endings become LF: blocks and chunks split at blank lines."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _kind(first: str) -> tuple[BlockKind, int | None]:
    line = first.lstrip(" ")
    if heading := HEADING.match(line):
        return "heading", len(heading.group(1))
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
        title = HEADING.match(first.lstrip(" "))
        plain = title.group(2) if kind == "heading" and title else markdown.strip()
        blocks.append(Block(kind=kind, text=plain, level=level, markdown=markdown))
    return blocks


def markdown_document(text: str, source: SourceInfo) -> Document:
    """A document of `text`'s blocks, for a step that works on Markdown."""
    return Document(source=source, blocks=markdown_blocks(text))


class MarkdownExtractor:
    name = "markdown"
    mime_types = frozenset({MIME_TYPE})

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ExtractionError("The document must be UTF-8 encoded") from None
        text = normalize_newlines(text)
        source = SourceInfo(
            filename=options.filename or "document.md",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        return markdown_document(text, source)
