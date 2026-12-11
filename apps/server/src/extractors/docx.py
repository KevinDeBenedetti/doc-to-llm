"""The `docx` extractor: a Word document's headings, paragraphs, lists, tables.

The archive passes `check_zip` first. python-docx parses its parts with lxml
without resolving entities, so a declared external entity (XXE) reads as
nothing. The body is read from its XML, in order, content controls opened:
a paragraph's text takes its runs, tracked insertions included, its tabs
and line breaks. Headings come from the `Title` style (level 1) and
`Heading N` (level N, at most 6). A paragraph with numbering, its own or
its style's, is a list item, numbered or bulleted as its numbering format
says and nested by its level; consecutive items make one list. Tables
become Markdown tables, a merged cell written once, a nested table's text
kept in its cell. The title and author of the core properties go to
`metadata`. Headers, footers, footnotes and text boxes are not read.
"""

import hashlib
import io
import re
from collections.abc import Iterator
from typing import Any, BinaryIO

import docx
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.archive import check_zip
from src.extractors.markup import escape, markdown_table

MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
HEADING_STYLE = re.compile(r"^Heading (\d)$")
# A nested list item's indent, per level: enough under "- " and "1. ".
LIST_INDENT = "    "

P, TBL, TR, TC = qn("w:p"), qn("w:tbl"), qn("w:tr"), qn("w:tc")
SDT, SDT_CONTENT = qn("w:sdt"), qn("w:sdtContent")
RUN, TEXT, TAB, BREAK, RETURN = (
    qn("w:r"),
    qn("w:t"),
    qn("w:tab"),
    qn("w:br"),
    qn("w:cr"),
)
VAL = qn("w:val")


def _heading_level(style: str) -> int | None:
    if style == "Title":
        return 1
    match = HEADING_STYLE.match(style)
    return min(int(match.group(1)), 6) if match else None


def _elements(parent: Any) -> Iterator[Any]:
    """The paragraphs and tables of `parent` in order, inside content controls too."""
    for child in parent.iterchildren():
        if child.tag == SDT:
            content = child.find(SDT_CONTENT)
            if content is not None:
                yield from _elements(content)
        elif child.tag in (P, TBL):
            yield child


def _text(paragraph: Any) -> str:
    """A paragraph's text: its runs' text, tabs and line breaks."""
    parts = []
    for element in paragraph.iter(TEXT, TAB, BREAK, RETURN):
        if element.getparent().tag != RUN:
            continue  # a tab stop of the paragraph's properties, not a tab
        if element.tag == TEXT:
            parts.append(element.text or "")
        else:
            parts.append("\t" if element.tag == TAB else "\n")
    return "".join(parts).strip()


def _cell_text(cell: Any) -> str:
    parts = []
    for element in _elements(cell):
        if element.tag == P:
            parts.append(_text(element))
        else:
            parts += [_cell_text(inner) for inner in element.iter(TC)]
    return " ".join(part for part in parts if part)


def _table(table: Any) -> str:
    """A table as Markdown: a cell merged over several columns is written once."""
    rows = []
    for row in table.iterchildren(TR):
        cells: list[str | None] = []
        for cell in row.iterchildren(TC):
            cells += [_cell_text(cell)] + [""] * (cell.grid_span - 1)
        rows.append(cells)
    width = max(len(row) for row in rows)
    return markdown_table([row + [""] * (width - len(row)) for row in rows])


class _Numbering:
    """The numbering definitions: the format of a list item at its level."""

    def __init__(self, document: Any) -> None:
        try:
            self.part = document.part.numbering_part.element
        except (KeyError, NotImplementedError):
            self.part = None

    def format(self, num_id: str, level: int) -> str:
        """`bullet`, `decimal`, ...; `bullet` when nothing defines it."""
        if self.part is None:
            return "bullet"
        abstract_ids = [
            num.find(qn("w:abstractNumId")).get(VAL)
            for num in self.part.findall(qn("w:num"))
            if num.get(qn("w:numId")) == num_id
        ]
        for abstract in self.part.findall(qn("w:abstractNum")):
            if abstract.get(qn("w:abstractNumId")) not in abstract_ids:
                continue
            for definition in abstract.findall(qn("w:lvl")):
                found = definition.find(qn("w:numFmt"))
                if definition.get(qn("w:ilvl")) == str(level) and found is not None:
                    return str(found.get(VAL))
        return "bullet"


def _numbering(paragraph: Paragraph) -> tuple[str, int] | None:
    """The numId and level of a paragraph's numbering, its own or its style's."""
    sources = [paragraph._p.pPr]
    style = paragraph.style
    while style is not None:
        sources.append(style.element.pPr)
        style = style.base_style
    for properties in sources:
        # An element at run time; python-docx types the attribute as its descriptor.
        numbering: Any = properties.numPr if properties is not None else None
        if numbering is None or numbering.numId is None:
            continue
        num_id = str(numbering.numId.val)
        if num_id == "0":
            return None  # numbering explicitly removed
        level = numbering.ilvl.val if numbering.ilvl is not None else 0
        return num_id, int(level)
    return None


def _blocks(document: Any) -> list[Block]:
    numbering = _Numbering(document)
    blocks: list[Block] = []
    items: list[str] = []

    def close_list() -> None:
        if items:
            blocks.append(Block(kind="list", text="\n".join(items)))
            items.clear()

    for element in _elements(document.element.body):
        if element.tag == TBL:
            close_list()
            if element.find(TR) is not None:
                blocks.append(Block(kind="table", text=_table(element)))
            continue
        text = _text(element)
        if not text:
            continue
        paragraph = Paragraph(element, document)
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        level = _heading_level(style)
        numbered = None if level else _numbering(paragraph)
        if numbered is not None:
            num_id, depth = numbered
            marker = "-" if numbering.format(num_id, depth) == "bullet" else "1."
            items.append(f"{LIST_INDENT * depth}{marker} {escape(text)}")
            continue
        close_list()
        blocks.append(
            Block(
                kind="heading" if level else "paragraph",
                text=escape(text),
                level=level,
            )
        )
    close_list()
    return blocks


class DocxExtractor:
    name = "docx"
    mime_types = frozenset({MIME_TYPE})

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        check_zip(raw)
        try:
            document = docx.Document(io.BytesIO(raw))
            blocks = _blocks(document)
            properties = document.core_properties
            metadata = {
                key: value.strip()
                for key, value in (
                    ("title", properties.title),
                    ("author", properties.author),
                )
                if value and value.strip()
            }
        except Exception:  # noqa: BLE001 - python-docx and lxml raise many types
            raise ExtractionError("The DOCX could not be read") from None
        source = SourceInfo(
            filename=options.filename or "document.docx",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        return Document(source=source, metadata=metadata, blocks=blocks)
