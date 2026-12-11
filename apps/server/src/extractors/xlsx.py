"""The `xlsx` extractor: a workbook's sheets as Markdown tables (#126).

The archive passes `check_zip` first; openpyxl reads it in read-only,
values-only mode. It parses the workbook's parts with lxml without resolving
entities, and streams its sheets and shared strings through defusedxml,
installed for it. Each sheet gives a level-2 heading and its used range as a
table, its first row the header; the size the sheet declares is not trusted.
A sheet is read up to MAX_SHEET_CELLS cells: past them it is cut, with a
note saying so. A formula gives the value the program that saved the file
cached, or nothing when it cached none; charts and images are not read.
"""

import datetime
import hashlib
import io
from typing import Any, BinaryIO

import openpyxl

from src.core.config import settings
from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.archive import check_zip
from src.extractors.markup import escape, markdown_table

MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime.datetime) and value.time() == datetime.time():
        return value.date().isoformat()
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    return str(value)


def _rows(sheet: Any, max_cells: int) -> tuple[list[list[str]], bool]:
    """The sheet's rows as text, and whether the cap cut them."""
    rows: list[list[str]] = []
    cells = 0
    # The size a sheet declares can be stale or huge: read its cells as stored.
    sheet.reset_dimensions()
    for values in sheet.iter_rows(values_only=True):
        if cells + len(values) > max_cells:
            if not rows:  # a first row wider than the cap: its first cells
                rows.append([_cell(value) for value in values[:max_cells]])
            return rows, True
        cells += len(values)
        rows.append([_cell(value) for value in values])
    return rows, False


def _trimmed(rows: list[list[str]]) -> list[list[str]]:
    """The used range: without the empty rows and columns around the data."""
    filled = [i for i, row in enumerate(rows) if any(row)]
    if not filled:
        return []
    rows = rows[filled[0] : filled[-1] + 1]
    columns = [i for row in rows for i, text in enumerate(row) if text]
    first, last = min(columns), max(columns) + 1
    return [(row + [""] * last)[first:last] for row in rows]


def _sheet_blocks(sheet: Any, max_cells: int) -> list[Block]:
    blocks = [Block(kind="heading", text=escape(sheet.title), level=2)]
    rows, cut = _rows(sheet, max_cells)
    table = _trimmed(rows)
    if table:
        blocks.append(Block(kind="table", text=markdown_table(table)))
    if cut:
        blocks.append(
            Block(
                kind="paragraph",
                text=f"The sheet has more than {max_cells} cells: "
                "only its first rows are kept.",
            )
        )
    return blocks


class XlsxExtractor:
    name = "xlsx"
    mime_types = frozenset({MIME_TYPE})

    def __init__(self, max_cells: int | None = None) -> None:
        # None reads MAX_SHEET_CELLS when a file is extracted.
        self.max_cells = max_cells

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        check_zip(raw)
        max_cells = (
            settings.max_sheet_cells if self.max_cells is None else self.max_cells
        )
        try:
            book = openpyxl.load_workbook(
                io.BytesIO(raw), read_only=True, data_only=True
            )
            try:
                blocks = [
                    block
                    for sheet in book.worksheets
                    for block in _sheet_blocks(sheet, max_cells)
                ]
            finally:
                book.close()
        except Exception:  # noqa: BLE001 - openpyxl raises many types
            raise ExtractionError("The XLSX could not be read") from None
        source = SourceInfo(
            filename=options.filename or "document.xlsx",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        return Document(source=source, blocks=blocks)
