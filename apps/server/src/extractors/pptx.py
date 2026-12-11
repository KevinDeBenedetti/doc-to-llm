"""The `pptx` extractor: a deck's slides as headings, text and tables (#126).

The archive passes `check_zip` first; python-pptx parses with lxml without
resolving entities. Each slide gives a level-2 heading from its title (none
when it has no title: its blocks still carry its number), then its shapes
from top to bottom (group shapes opened): the text of a body placeholder of
two paragraphs or more as a list nested by paragraph level, any other text
frame as paragraphs, a table as a Markdown table (a merged cell written
once). Every block's `page` is its slide's number. Notes and charts are not
read.
"""

import hashlib
import io
from collections.abc import Iterator
from typing import Any, BinaryIO

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER

from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.archive import check_zip
from src.extractors.markup import escape, markdown_table

MIME_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
# Placeholders whose paragraphs are bullets.
LIST_PLACEHOLDERS = {PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT}
LIST_INDENT = "    "


def _shapes(shapes: Any) -> Iterator[Any]:
    """Shapes top to bottom, then left to right; a group's shapes in its place."""

    def position(shape: Any) -> tuple[int, int]:
        return (shape.top or 0, shape.left or 0)

    for shape in sorted(shapes, key=position):
        if hasattr(shape, "shapes"):  # a group shape
            yield from _shapes(shape.shapes)
        else:
            yield shape


def _is_list(shape: Any) -> bool:
    if not shape.is_placeholder:
        return False
    return shape.placeholder_format.type in LIST_PLACEHOLDERS


def _text_blocks(shape: Any, page: int) -> list[Block]:
    paragraphs = [
        (paragraph.level, text)
        for paragraph in shape.text_frame.paragraphs
        if (text := " ".join(paragraph.text.split()))
    ]
    if not paragraphs:
        return []
    if _is_list(shape) and len(paragraphs) > 1:
        items = [f"{LIST_INDENT * level}- {escape(text)}" for level, text in paragraphs]
        return [Block(kind="list", text="\n".join(items), page=page)]
    return [
        Block(kind="paragraph", text=escape(text), page=page) for _, text in paragraphs
    ]


def _table(shape: Any) -> str:
    rows = [
        ["" if cell.is_spanned else cell.text for cell in row.cells]
        for row in shape.table.rows
    ]
    return markdown_table(rows)


def _slide_blocks(slide: Any, page: int) -> list[Block]:
    blocks = []
    title = slide.shapes.title
    if title is not None and (text := " ".join(title.text.split())):
        blocks.append(Block(kind="heading", text=escape(text), level=2, page=page))
    for shape in _shapes(slide.shapes):
        if title is not None and shape.shape_id == title.shape_id:
            continue
        if shape.has_table:
            blocks.append(Block(kind="table", text=_table(shape), page=page))
        elif shape.has_text_frame:
            blocks += _text_blocks(shape, page)
    return blocks


class PptxExtractor:
    name = "pptx"
    mime_types = frozenset({MIME_TYPE})

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        check_zip(raw)
        try:
            presentation = Presentation(io.BytesIO(raw))
            blocks = [
                block
                for number, slide in enumerate(presentation.slides, start=1)
                for block in _slide_blocks(slide, number)
            ]
            pages = len(presentation.slides)
        except Exception:  # noqa: BLE001 - python-pptx and lxml raise many types
            raise ExtractionError("The PPTX could not be read") from None
        source = SourceInfo(
            filename=options.filename or "document.pptx",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
            pages=pages or None,
        )
        return Document(source=source, blocks=blocks)
