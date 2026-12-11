"""The `text` exporter: the blocks' text without Markdown markup.

Heading marks, emphasis, link and image targets, quote marks, fences, `$$`
lines, thematic breaks and a table's separator row go; list markers and a
table's cells stay, as plain text writes them. One blank line between
blocks. A pass of regular expressions, not a CommonMark parser: emphasis
follows the common forms only, and `__init__` reads as strong emphasis, as
CommonMark reads it.
"""

import re

from src.domain.document import Block
from src.domain.ports import Artifact
from src.exporters.markdown import require_document
from src.markdown.structure import FENCE

# A link's target may hold one level of parentheses: foo_(bar).
LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()\s]|\([^()]*\))*\)")
AUTOLINK = re.compile(r"<((?:https?|mailto):[^>\s]+)>")
# `code`, whose content is kept as it is; an escaped backtick opens none.
INLINE_CODE = re.compile(r"(?<![\\`])(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
# An underscore inside a word (snake_case) is no delimiter, nor an escaped
# mark (\*).
EMPHASIS = re.compile(
    r"(?<!\\)(\*\*|~~|\*)(?=\S)(.+?)(?<=[^\s\\])\1"
    r"|(?<![\w\\])(__|_)(?=\S)(.+?)(?<=[^\s\\])\3(?!\w)",
    re.DOTALL,
)
ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~>])")
QUOTE = re.compile(r"^\s*(?:>\s?)+")
TABLE_RULE = re.compile(r"\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*")
THEMATIC_BREAK = re.compile(r"\s*([-*_])(\s*\1){2,}\s*")


def _plain(text: str) -> str:
    """`text` with its inline markup removed, code spans kept as they are."""
    text = AUTOLINK.sub(r"\1", LINK.sub(r"\1", text))
    parts = []
    position = 0
    for match in INLINE_CODE.finditer(text):
        parts.append(_unmark(text[position : match.start()]))
        parts.append(match.group(2))
        position = match.end()
    parts.append(_unmark(text[position:]))
    return "".join(parts)


def _unmark(text: str) -> str:
    previous = None
    # Nested emphasis (**_a_**) takes one pass per level.
    while previous != text:
        previous = text
        text = EMPHASIS.sub(lambda match: match.group(2) or match.group(4), text)
    return ESCAPE.sub(r"\1", text)


def block_text(block: Block) -> str:
    """A block as plain text."""
    if block.kind == "heading":
        return _plain(block.text)
    lines = block.to_markdown().strip("\n").split("\n")
    match block.kind:
        case "code":
            # The opening fence may name a language; the closing one is bare.
            if lines and FENCE.match(lines[0]):
                lines = lines[1:]
            if lines and FENCE.fullmatch(lines[-1].rstrip()):
                lines = lines[:-1]
            return "\n".join(lines)
        case "formula":
            return "\n".join(line for line in lines if line.strip() != "$$")
        case "table":
            rows = [line for line in lines if not TABLE_RULE.fullmatch(line)]
            return _plain("\n".join(rows))
        case _:
            kept = [
                QUOTE.sub("", line)
                for line in lines
                if not THEMATIC_BREAK.fullmatch(line)
            ]
            return _plain("\n".join(kept))


class PlainTextExporter:
    format = "text"
    media_type = "text/plain; charset=utf-8"

    def export(self, artifact: Artifact) -> bytes:
        blocks = require_document(artifact, self.format).blocks
        texts = [text for block in blocks if (text := block_text(block)).strip()]
        if not texts:
            return b""
        return ("\n\n".join(texts) + "\n").encode("utf-8")
