"""DOCX extraction, behind the ZIP checks every Office extractor runs (#125).

The DOCX files are built here with python-docx; the hostile ones are a built
file rewritten, or a ZIP made by hand.
"""

import asyncio
import io
import zipfile

import docx
import pytest

from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.archive import check_zip
from src.extractors.docx import DocxExtractor


def report():
    document = docx.Document()
    document.core_properties.title = "Annual report"
    document.core_properties.author = "Finance team"
    document.add_heading("Annual report", level=0)
    document.add_paragraph("Sales grew in every region this year.")
    document.add_heading("Highlights", level=1)
    document.add_paragraph("Two new offices", style="List Bullet")
    document.add_paragraph("Twelve hires", style="List Bullet")
    document.add_heading("Results by region", level=2)
    table = document.add_table(rows=3, cols=2)
    for row, cells in zip(
        table.rows,
        [("Region", "Sales"), ("North", "120"), ("South", "95")],
        strict=True,
    ):
        for cell, text in zip(row.cells, cells, strict=True):
            cell.text = text
    document.add_paragraph("")
    document.add_paragraph("A line with # and <b> in it.")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def extract(data):
    return asyncio.run(
        DocxExtractor().extract(
            io.BytesIO(data), ExtractOptions(filename="report.docx")
        )
    )


def test_a_docx_gives_its_headings_list_table_and_properties():
    doc = extract(report())

    assert [(block.kind, block.level, block.text) for block in doc.blocks] == [
        ("heading", 1, "Annual report"),
        ("paragraph", None, "Sales grew in every region this year."),
        ("heading", 1, "Highlights"),
        ("list", None, "- Two new offices\n- Twelve hires"),
        ("heading", 2, "Results by region"),
        (
            "table",
            None,
            "| Region | Sales |\n| --- | --- |\n| North | 120 |\n| South | 95 |",
        ),
        ("paragraph", None, "A line with \\# and \\<b\\> in it."),
    ]
    assert doc.metadata == {"title": "Annual report", "author": "Finance team"}
    assert doc.source.mime == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


def rewritten(data, name, change):
    """`data` with the part `name` passed through `change`."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            part = source.read(info)
            target.writestr(info, change(part) if info.filename == name else part)
    return out.getvalue()


def test_an_external_entity_is_not_resolved():
    def declare_entity(xml):
        declaration = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            b'<!DOCTYPE w:document [<!ENTITY xxe SYSTEM "file:///etc/hosts">]>'
        )
        body = xml.split(b"?>", 1)[1]
        return declaration + body.replace(b"Sales grew", b"&xxe;Sales grew", 1)

    data = rewritten(report(), "word/document.xml", declare_entity)

    doc = extract(data)

    # Read without the entity: the run that held it loses its text, the
    # document is read on, and nothing of the file it named comes in.
    text = doc.to_markdown()
    assert "## Results by region" in text
    assert "localhost" not in text


def zip_of(*entries, compression=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return out.getvalue()


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (zip_of(("../x", b"escape")), "path"),
        (zip_of(("/etc/x", b"absolute")), "path"),
        (zip_of(("C:/x", b"drive")), "path"),
        (zip_of(("bomb", b"\0" * 20_000_000)), "compressed"),
        (zip_of(*((f"f{n}", b"x") for n in range(11))), "entries"),
        (
            zip_of(("big", bytes(range(256)) * 5000), compression=zipfile.ZIP_STORED),
            "inflated",
        ),
        (b"PK\x03\x04 not really a zip", "ZIP"),
    ],
    ids=["dotdot", "absolute", "drive", "ratio", "entries", "inflated", "broken"],
)
def test_a_hostile_archive_is_refused(data, reason):
    max_bytes = 100_000_000 if reason == "compressed" else 1_000_000
    with pytest.raises(ExtractionError, match=reason):
        check_zip(data, max_entries=10, max_bytes=max_bytes)


def test_a_small_part_may_compress_well():
    # A large empty table compresses past 100 to 1; it is no bomb.
    check_zip(zip_of(("table", b"<w:tc/>" * 200_000)), max_entries=10, max_bytes=10**8)


def test_a_normal_docx_passes_the_archive_checks():
    check_zip(report(), max_entries=1000, max_bytes=100_000_000)


def test_the_docx_extractor_checks_the_archive_first():
    bomb = rewritten(report(), "word/document.xml", lambda xml: xml + b" " * 20_000_000)

    with pytest.raises(ExtractionError, match="compressed"):
        extract(bomb)


def test_an_unreadable_docx_is_refused():
    data = zip_of(("[Content_Types].xml", b"<Types/>"), ("word/document.xml", b"<w:"))

    with pytest.raises(ExtractionError, match="could not be read"):
        extract(data)


def numbered(document, text, num_id, level=0, style=None):
    """A paragraph in numbering `num_id` at `level`, as Word writes a list."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    paragraph = document.add_paragraph(text, style=style)
    properties = paragraph._p.get_or_add_pPr()
    numbering = OxmlElement("w:numPr")
    for tag, value in (("w:ilvl", level), ("w:numId", num_id)):
        element = OxmlElement(tag)
        element.set(qn("w:val"), str(value))
        numbering.append(element)
    properties.append(numbering)
    return paragraph


def numbering_ids(document):
    """The numId of the template's bullet list and of its decimal list."""
    from docx.oxml.ns import qn

    part = document.part.numbering_part.element
    formats = {}
    for num in part.findall(qn("w:num")):
        abstract_id = num.find(qn("w:abstractNumId")).get(qn("w:val"))
        abstract = next(
            a
            for a in part.findall(qn("w:abstractNum"))
            if a.get(qn("w:abstractNumId")) == abstract_id
        )
        fmt = abstract.find(qn("w:lvl")).find(qn("w:numFmt")).get(qn("w:val"))
        formats.setdefault(fmt, num.get(qn("w:numId")))
    return formats["bullet"], formats["decimal"]


def saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_lists_follow_their_numbering_not_their_style_name():
    document = docx.Document()
    bullet, decimal = numbering_ids(document)
    numbered(document, "First step", decimal, style="List Paragraph")
    numbered(document, "Second step", decimal, style="List Paragraph")
    numbered(document, "Detail", bullet, level=1, style="List Paragraph")
    document.add_paragraph("An indented note", style="List Paragraph")
    numbered(document, "Introduction", decimal, style="Heading 1")

    doc = extract(saved(document))

    assert [(block.kind, block.text) for block in doc.blocks] == [
        ("list", "1. First step\n1. Second step\n    - Detail"),
        ("paragraph", "An indented note"),
        ("heading", "Introduction"),
    ]


def test_every_line_of_a_paragraph_is_escaped():
    document = docx.Document()
    paragraph = document.add_paragraph("Heading-ish")
    paragraph.add_run().add_break()
    paragraph.add_run("---")
    paragraph.add_run().add_break()
    paragraph.add_run("- not a list")

    doc = extract(saved(document))

    assert doc.blocks[0].text == "Heading-ish\n\\---\n\\- not a list"


def test_merged_cells_are_written_once_and_nested_tables_kept():
    document = docx.Document()
    table = document.add_table(rows=2, cols=3)
    for cell, text in zip(table.rows[0].cells, ("A", "B", "C"), strict=True):
        cell.text = text
    merged = table.cell(1, 0).merge(table.cell(1, 1))
    merged.text = "Merged"
    inner = table.cell(1, 2).add_table(rows=1, cols=2)
    inner.cell(0, 0).text = "inner1"
    inner.cell(0, 1).text = "inner2"

    [block] = extract(saved(document)).blocks

    assert (
        block.text
        == "| A | B | C |\n| --- | --- | --- |\n| Merged |  | inner1 inner2 |"
    )


def test_tracked_insertions_and_content_controls_are_read():
    from docx.oxml import parse_xml

    document = docx.Document()
    namespace = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = document.element.body
    body.insert(
        0,
        parse_xml(
            f"<w:p {namespace}><w:r><w:t>Kept</w:t></w:r>"
            '<w:ins w:id="1" w:author="a"><w:r><w:t xml:space="preserve"> inserted text</w:t></w:r></w:ins>'
            '<w:del w:id="2" w:author="a"><w:r><w:delText> deleted</w:delText></w:r></w:del></w:p>'
        ),
    )
    body.insert(
        1,
        parse_xml(
            f"<w:sdt {namespace}><w:sdtContent><w:p><w:r><w:t>In a control</w:t></w:r></w:p>"
            "</w:sdtContent></w:sdt>"
        ),
    )

    doc = extract(saved(document))

    assert [block.text for block in doc.blocks] == [
        "Kept inserted text",
        "In a control",
    ]
