"""PPTX and XLSX extraction (#126): slides and sheets as blocks.

The files are built here with python-pptx and openpyxl.
"""

import asyncio
import datetime
import io
import re
import zipfile

import openpyxl
import pytest
from pptx import Presentation
from pptx.util import Inches

from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.pptx import PptxExtractor
from src.extractors.xlsx import XlsxExtractor


def deck():
    presentation = Presentation()
    title_slide = presentation.slides.add_slide(presentation.slide_layouts[0])
    title_slide.shapes.title.text = "Quarterly review"
    title_slide.placeholders[1].text = "Finance <team>"

    bullets = presentation.slides.add_slide(presentation.slide_layouts[1])
    bullets.shapes.title.text = "Highlights"
    frame = bullets.placeholders[1].text_frame
    frame.text = "Two new offices"
    detail = frame.add_paragraph()
    detail.text = "Lyon and Nantes"
    detail.level = 1
    frame.add_paragraph().text = "Twelve hires"

    table_slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    table_slide.shapes.title.text = "Results"
    table = table_slide.shapes.add_table(
        3, 2, Inches(1), Inches(2), Inches(4), Inches(1.5)
    ).table
    for row, cells in enumerate(
        [("Region", "Sales"), ("North", "120"), ("South", "95")]
    ):
        for column, text in enumerate(cells):
            table.cell(row, column).text = text
    box = table_slide.shapes.add_textbox(Inches(1), Inches(4), Inches(4), Inches(1))
    box.text_frame.text = "Figures in thousands."

    out = io.BytesIO()
    presentation.save(out)
    return out.getvalue()


def workbook(rows=3):
    book = openpyxl.Workbook()
    sales = book.active
    sales.title = "Sales"
    sales.append(["Region", "Sales", "Updated"])
    sales.append(["North", 120, datetime.date(2026, 1, 31)])
    sales.append(["South", 95.5, None])
    notes = book.create_sheet("Notes | 2026")
    for n in range(rows):
        notes.append([f"r{n}", n])
    book.create_sheet("Empty")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def extract(extractor, data, filename):
    return asyncio.run(
        extractor.extract(io.BytesIO(data), ExtractOptions(filename=filename))
    )


def test_a_deck_gives_a_heading_per_slide_its_text_and_tables():
    doc = extract(PptxExtractor(), deck(), "review.pptx")

    assert [(b.kind, b.level, b.page, b.text) for b in doc.blocks] == [
        ("heading", 2, 1, "Quarterly review"),
        ("paragraph", None, 1, "Finance \\<team\\>"),
        ("heading", 2, 2, "Highlights"),
        ("list", None, 2, "- Two new offices\n    - Lyon and Nantes\n- Twelve hires"),
        ("heading", 2, 3, "Results"),
        (
            "table",
            None,
            3,
            "| Region | Sales |\n| --- | --- |\n| North | 120 |\n| South | 95 |",
        ),
        ("paragraph", None, 3, "Figures in thousands."),
    ]
    assert doc.source.pages == 3


def test_a_workbook_gives_a_table_per_sheet():
    doc = extract(XlsxExtractor(), workbook(), "sales.xlsx")

    assert [(b.kind, b.level, b.text) for b in doc.blocks] == [
        ("heading", 2, "Sales"),
        (
            "table",
            None,
            "| Region | Sales | Updated |\n| --- | --- | --- |\n"
            "| North | 120 | 2026-01-31 |\n| South | 95.5 |  |",
        ),
        ("heading", 2, "Notes \\| 2026"),
        ("table", None, "| r0 | 0 |\n| --- | --- |\n| r1 | 1 |\n| r2 | 2 |"),
        ("heading", 2, "Empty"),
    ]


def test_a_sheet_past_the_cell_cap_is_cut_with_a_note():
    doc = extract(XlsxExtractor(max_cells=10), workbook(rows=100), "sales.xlsx")

    notes = [b.text for b in doc.blocks if b.kind == "paragraph"]
    tables = [b.text for b in doc.blocks if b.kind == "table"]
    assert notes == ["The sheet has more than 10 cells: only its first rows are kept."]
    assert tables[1].count("\n") == 5  # header, rule and four rows: 10 cells


@pytest.mark.parametrize(
    ("extractor", "name"),
    [(PptxExtractor(), "deck.pptx"), (XlsxExtractor(), "book.xlsx")],
)
def test_a_broken_office_file_is_refused(extractor, name):
    with pytest.raises(ExtractionError):
        extract(extractor, b"PK\x03\x04 not a zip", name)


@pytest.mark.parametrize(
    ("extractor", "name"),
    [(PptxExtractor(), "deck.pptx"), (XlsxExtractor(), "book.xlsx")],
)
def test_an_archive_that_is_no_office_file_is_refused(extractor, name):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("readme.txt", "hello")

    with pytest.raises(ExtractionError, match="could not be read"):
        extract(extractor, out.getvalue(), name)


def test_a_sheet_reads_its_used_range_not_from_a1():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Offset"
    sheet["C5"], sheet["D5"] = "Region", "Sales"
    sheet["C6"], sheet["D6"] = "North", 120
    out = io.BytesIO()
    book.save(out)

    doc = extract(XlsxExtractor(), out.getvalue(), "offset.xlsx")

    assert doc.blocks[1].text == "| Region | Sales |\n| --- | --- |\n| North | 120 |"


def test_openpyxl_parses_through_defusedxml():
    import openpyxl.xml

    assert openpyxl.xml.DEFUSEDXML


def with_dimension(data, ref):
    """The workbook with its first sheet declaring `ref` as its size."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w") as target,
    ):
        for entry in source.infolist():
            content = source.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                content = re.sub(
                    rb'<dimension ref="[^"]*"',
                    f'<dimension ref="{ref}"'.encode(),
                    content,
                )
            target.writestr(entry, content)
    return out.getvalue()


@pytest.mark.parametrize("ref", ["A1", "A1:XFD1048576"])
def test_a_stale_declared_size_is_not_trusted(ref):
    doc = extract(XlsxExtractor(), with_dimension(workbook(), ref), "sales.xlsx")

    assert doc.blocks[1].text.startswith(
        "| Region | Sales | Updated |\n| --- | --- | --- |\n| North |"
    )
    assert "cells" not in doc.to_markdown()


def test_a_first_row_wider_than_the_cap_is_cut_not_dropped():
    book = openpyxl.Workbook()
    book.active.append([f"c{n}" for n in range(50)])
    out = io.BytesIO()
    book.save(out)

    doc = extract(XlsxExtractor(max_cells=20), out.getvalue(), "wide.xlsx")

    assert doc.blocks[1].text.startswith("| c0 | c1 |")
    assert doc.blocks[1].text.split("\n")[0].count("|") == 21
    assert doc.blocks[2].kind == "paragraph"
