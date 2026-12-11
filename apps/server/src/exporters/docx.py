"""The `docx` exporter: the document as an editable Word file.

Built in memory on python-docx's default template. Headings take Word's
heading styles by level, lists its List Bullet and List Number styles by
depth (three levels; deeper items stay at the third), tables become Word
tables, code and formulas a monospace `Code` style, quotes the Quote style,
and an image its alternative text. Inline Markdown (emphasis, links) is
written as plain text. Each top-level numbered list counts from its own first
number. Characters XML cannot hold (control characters, as pasted terminal
output carries) are dropped.
"""

import io
import re

import docx
from docx.document import Document as WordDocument
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Pt
from docx.text.paragraph import Paragraph

from src.domain.document import Block
from src.domain.ports import Artifact
from src.exporters.markdown import require_document
from src.exporters.text import QUOTE, TABLE_RULE, _plain, block_text
from src.extractors.detect import DOCX

LIST_ITEM = re.compile(r"^(\s*)([-*+]|(\d+)[.)])\s+(.*)$")
# A table row's cell separators: a pipe not escaped.
CELL = re.compile(r"(?<!\\)\|")
# Not allowed in XML 1.0: control characters but tab, newline and return.
NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
MAX_LIST_DEPTH = 3
CODE_STYLE = "Code"


def _xml(text: str) -> str:
    return NOT_XML.sub("", text)


def _code_style(word: WordDocument) -> None:
    style = word.styles.add_style(CODE_STYLE, WD_STYLE_TYPE.PARAGRAPH)
    style.base_style = word.styles["Normal"]
    style.font.name = "Courier New"
    style.font.size = Pt(9)


def _restart_numbering(word: WordDocument, items: list[Paragraph], start: int) -> None:
    """Number `items` as a list of their own, counting from `start`.

    Paragraphs of the List Number style share one Word list; a new numbering
    instance of the same definition restarts the count.
    """
    style = word.styles["List Number"].element
    numbering = word.part.numbering_part.element
    shared = numbering.num_having_numId(style.pPr.numPr.numId.val)
    num = numbering.add_num(shared.abstractNumId.val)
    num.add_lvlOverride(ilvl=0).add_startOverride(start)
    for item in items:
        num_pr = item._p.get_or_add_pPr().get_or_add_numPr()
        num_pr.get_or_add_ilvl().val = 0
        num_pr.get_or_add_numId().val = num.numId


def _list(word: WordDocument, block: Block) -> None:
    item = None
    # The indents of the open levels: an item deeper than the last nests one
    # level, whatever its number of spaces.
    indents: list[int] = []
    numbered: list[Paragraph] = []
    start = 1
    for line in block.to_markdown().split("\n"):
        if match := LIST_ITEM.match(line):
            spaces, _marker, number, text = match.groups()
            indent = len(spaces.expandtabs(4))
            while indents and indent < indents[-1]:
                indents.pop()
            if not indents or indent > indents[-1]:
                indents.append(indent)
            depth = min(len(indents), MAX_LIST_DEPTH) - 1
            kind = "List Number" if number else "List Bullet"
            style = kind if depth == 0 else f"{kind} {depth + 1}"
            item = word.add_paragraph(_xml(_plain(text)), style=style)
            if number and depth == 0:
                if not numbered:
                    start = int(number)
                numbered.append(item)
        elif item is not None and line.strip():
            # A continuation line of the item above.
            item.add_run(" " + _xml(_plain(line.strip())))
    if numbered:
        _restart_numbering(word, numbered, start)


def _table(word: WordDocument, block: Block) -> None:
    rows = [
        [_xml(_plain(cell.strip())) for cell in CELL.split(line.strip().strip("|"))]
        for line in block.to_markdown().strip("\n").split("\n")
        if line.strip() and not TABLE_RULE.fullmatch(line)
    ]
    if not rows:
        return
    width = max(len(row) for row in rows)
    table = word.add_table(rows=len(rows), cols=width, style="Table Grid")
    for cells, row in zip(table.rows, rows, strict=True):
        for cell, text in zip(cells.cells, row, strict=False):
            cell.text = text


def _block(word: WordDocument, block: Block) -> None:
    match block.kind:
        case "heading":
            word.add_heading(_xml(_plain(block.text)), level=block.level or 1)
        case "list":
            _list(word, block)
        case "table":
            _table(word, block)
        case "code" | "formula":
            word.add_paragraph(_xml(block_text(block)), style=CODE_STYLE)
        case "image":
            word.add_paragraph(_xml(f"[Image: {_plain(block.text)}]"))
        case _:
            quoted = QUOTE.match(block.to_markdown().lstrip("\n")) is not None
            text = _xml(block_text(block))
            if text.strip():
                word.add_paragraph(text, style="Quote" if quoted else None)


def _property(value: object) -> str:
    """A metadata value fit for a core property: a string, else empty."""
    return _xml(value) if isinstance(value, str) else ""


class DocxExporter:
    format = "docx"
    media_type = DOCX

    def export(self, artifact: Artifact) -> bytes:
        source = require_document(artifact, self.format)
        word = docx.Document()
        _code_style(word)
        word.core_properties.title = _property(source.metadata.get("title"))
        word.core_properties.language = _property(source.metadata.get("language"))
        for block in source.blocks:
            _block(word, block)
        buffer = io.BytesIO()
        word.save(buffer)
        return buffer.getvalue()
