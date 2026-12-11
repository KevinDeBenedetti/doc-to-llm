"""PDF extraction: headings, paragraphs, tables and pages (#124).

The PDFs are built here with reportlab: real fonts, a ruled table, a page
break. tests/fixtures/report.html is the same report as a source an office
suite converts, for a check by hand (see its comment).
"""

import asyncio
import io

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Table,
    TableStyle,
)

from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.pdf import PdfExtractor

STYLES = getSampleStyleSheet()


def pdf_of(*flowables):
    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4).build(list(flowables))
    return out.getvalue()


def report():
    table = Table([["Region", "Sales"], ["North", "120"], ["South", "95"]])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
    return pdf_of(
        Paragraph("Annual report", STYLES["Title"]),
        Paragraph(
            "Sales grew in every region this year. The team opened two new "
            "offices and hired twelve people, which the next pages describe in "
            "more detail than this first paragraph can.",
            STYLES["BodyText"],
        ),
        Paragraph("Results by region", STYLES["Heading2"]),
        table,
        PageBreak(),
        Paragraph("Outlook", STYLES["Heading2"]),
        Paragraph(
            "Next year the company plans to enter two more markets.",
            STYLES["BodyText"],
        ),
    )


def extract(data, extractor=None):
    extractor = extractor or PdfExtractor()
    return asyncio.run(
        extractor.extract(io.BytesIO(data), ExtractOptions(filename="report.pdf"))
    )


def test_a_report_gives_its_headings_paragraphs_and_table_with_pages():
    doc = extract(report())

    assert [(b.kind, b.level, b.page) for b in doc.blocks] == [
        ("heading", 1, 1),
        ("paragraph", None, 1),
        ("heading", 2, 1),
        ("table", None, 1),
        ("heading", 2, 2),
        ("paragraph", None, 2),
    ]
    texts = [block.text for block in doc.blocks]
    assert texts[0] == "Annual report"
    assert texts[1].startswith("Sales grew in every region this year. The team")
    assert texts[1].endswith("than this first paragraph can.")
    assert texts[3] == (
        "| Region | Sales |\n| --- | --- |\n| North | 120 |\n| South | 95 |"
    )
    assert texts[4:] == [
        "Outlook",
        "Next year the company plans to enter two more markets.",
    ]
    assert doc.source.pages == 2
    assert doc.source.mime == "application/pdf"
    assert all(block.bbox is not None for block in doc.blocks)


def test_a_pdf_over_the_page_limit_is_refused():
    pages = [Paragraph(f"Page {n}", STYLES["BodyText"]) for n in range(3)]
    data = pdf_of(pages[0], PageBreak(), pages[1], PageBreak(), pages[2])

    with pytest.raises(ExtractionError, match="more than 2 pages"):
        extract(data, PdfExtractor(max_pages=2))


@pytest.mark.parametrize(
    "data",
    [report()[:600], b"%PDF-1.7\nnot a pdf at all\n%%EOF\n"],
    ids=["truncated", "garbage"],
)
def test_an_unreadable_pdf_is_refused(data):
    with pytest.raises(ExtractionError, match="could not be read"):
        extract(data)


def test_a_page_without_text_gives_no_block():
    doc = extract(pdf_of(PageBreak(), Paragraph("Second", STYLES["BodyText"])))

    assert [(block.text, block.page) for block in doc.blocks] == [("Second", 2)]
    assert doc.source.pages == 2


def test_text_that_looks_like_markdown_stays_text():
    # reportlab reads tags: &lt; draws a literal "<".
    lines = ["# not a heading", "| a | b |", "- item", "&lt;script&gt;x"]
    data = pdf_of(*(Paragraph(line, STYLES["BodyText"]) for line in lines))

    doc = extract(data)

    assert doc.to_markdown() == (
        "\\# not a heading \\| a \\| b \\| - item \\<script\\>x"
    )


def test_a_larger_first_letter_does_not_make_a_heading():
    body = STYLES["BodyText"]
    data = pdf_of(
        Paragraph('<font size="14">W</font>ord with a drop cap on a body line.', body),
        Paragraph("Another body line, long enough to set the body size.", body),
    )

    doc = extract(data)

    assert [block.kind for block in doc.blocks] == ["paragraph"]


def encrypted(user_password):
    from reportlab.lib.pdfencrypt import StandardEncryption

    out = io.BytesIO()
    SimpleDocTemplate(
        out,
        pagesize=A4,
        encrypt=StandardEncryption(user_password, ownerPassword="owner"),
    ).build([Paragraph("Hello", STYLES["BodyText"])])
    return out.getvalue()


def test_a_pdf_locked_by_a_password_is_refused():
    with pytest.raises(ExtractionError, match="could not be read"):
        extract(encrypted("secret"))


def test_a_pdf_with_an_owner_password_only_is_read():
    # Anyone may open it; the owner password only restricts editing.
    assert [block.text for block in extract(encrypted("")).blocks] == ["Hello"]


def test_a_page_limit_of_zero_refuses_any_pdf():
    with pytest.raises(ExtractionError, match="more than 0 pages"):
        extract(report(), PdfExtractor(max_pages=0))
