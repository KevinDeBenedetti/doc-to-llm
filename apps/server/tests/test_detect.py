"""The type of an upload comes from its bytes, never from its name alone."""

import io
import zipfile

import pytest

from src.extractors.detect import (
    DOCX,
    PPTX,
    XLSX,
    TypeMismatch,
    detect_mime,
)

PDF_BYTES = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n"
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
)


def zip_of(*names: str) -> bytes:
    """A ZIP archive holding an empty entry per name, in that order."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "<x/>")
    return buffer.getvalue()


# An Office package names its parts in [Content_Types].xml first.
DOCX_BYTES = zip_of("[Content_Types].xml", "_rels/.rels", "word/document.xml")
XLSX_BYTES = zip_of("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml")
PPTX_BYTES = zip_of("[Content_Types].xml", "_rels/.rels", "ppt/presentation.xml")
PLAIN_ZIP = zip_of("notes.txt")


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PDF_BYTES, "application/pdf"),
        (PNG_BYTES, "image/png"),
        (DOCX_BYTES, DOCX),
        (XLSX_BYTES, XLSX),
        (PPTX_BYTES, PPTX),
        (PLAIN_ZIP, "application/zip"),
    ],
)
def test_binary_formats_are_known_by_their_content_without_a_name(data, expected):
    assert detect_mime(data, None) == expected


def test_an_office_part_far_into_the_archive_still_names_the_format():
    # A large first entry pushes word/ past the bytes a signature scan reads.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("docProps/thumbnail.jpeg", bytes(range(256)) * 400)
        archive.writestr("word/document.xml", "<w:document/>")

    assert detect_mime(buffer.getvalue(), "report.docx") == DOCX


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (PLAIN_ZIP, "invoice.pdf"),  # an archive passed off as a PDF
        (PDF_BYTES, "notes.md"),  # a binary file passed off as text
        (DOCX_BYTES, "sheet.xlsx"),  # one Office format for another
        (b"# Title\n\nText", "report.pdf"),  # text passed off as a PDF
        (b"\x00\x01\x02 not any known format", "scan.png"),
    ],
)
def test_an_extension_naming_another_type_than_the_content_is_refused(data, filename):
    with pytest.raises(TypeMismatch):
        detect_mime(data, filename)


def test_the_extension_may_be_upper_case():
    assert detect_mime(PDF_BYTES, "REPORT.PDF") == "application/pdf"


@pytest.mark.parametrize(
    ("data", "filename", "expected"),
    [
        (b"# Guide\n\nSome text.", "guide.md", "text/markdown"),
        (b"# Guide\n\nSome text.", None, "text/markdown"),
        (b"<!DOCTYPE html>\n<html><body>Hi</body></html>", None, "text/html"),
        (b"  <html lang='en'><body>Hi</body></html>", "page", "text/html"),
        (b"<p>Hi</p>", "page.htm", "text/html"),
        # Plain text is read as Markdown, as the routes do.
        (b"Plain notes", "notes.txt", "text/markdown"),
        # A byte order mark does not hide an HTML page.
        (b"\xef\xbb\xbf<!doctype html><html></html>", None, "text/html"),
        # Markdown may start with HTML: its extension decides.
        (b"<div align='center'>Logo</div>\n\n# Title", "README.md", "text/markdown"),
    ],
)
def test_utf8_text_is_markdown_or_html(data, filename, expected):
    assert detect_mime(data, filename) == expected


@pytest.mark.parametrize("text", [b"BMW makes cars.", b"MZ: a note", b"GIF or PNG?"])
def test_text_starting_with_the_letters_of_a_binary_signature_is_text(text):
    assert detect_mime(text, "notes.md") == "text/markdown"


@pytest.mark.parametrize("text", [b"%PDF-1.7\n1 0 obj", b"{\\rtf1 Hello}"])
def test_a_text_based_format_named_as_markdown_is_still_refused(text):
    with pytest.raises(TypeMismatch):
        detect_mime(text, "notes.md")


@pytest.mark.parametrize(
    "data",
    [
        "caf\xe9".encode("latin-1"),  # not UTF-8
        b"text\x00with a NUL byte",
    ],
)
def test_bytes_that_are_neither_a_known_format_nor_text_are_unknown(data):
    assert detect_mime(data, "notes") == "application/octet-stream"
