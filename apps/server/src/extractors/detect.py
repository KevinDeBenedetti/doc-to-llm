"""The type of an upload, from its bytes, never from its name alone (#85).

Binary formats are known by their signature (`filetype`), the ZIP-based Office
formats by the parts their archive holds, and UTF-8 text is Markdown or HTML.
A name whose extension names another type than the content is refused: a ZIP
renamed `.pdf` never reaches a PDF parser.
"""

import re

import filetype

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
ZIP = "application/zip"
MARKDOWN = "text/markdown"
HTML = "text/html"
UNKNOWN = "application/octet-stream"
TEXT_TYPES = frozenset({MARKDOWN, HTML})
# The formats whose files may be text from end to end. Any other signature on
# text is a coincidence: "BM" starts a bitmap, and a page about BMW.
TEXT_BASED = frozenset({"application/pdf", "application/rtf", "application/postscript"})

# The part every package of an Office format holds. Its name is stored as is
# in the archive, so a byte search finds it without parsing the directory,
# however many entries a hostile archive lists.
OFFICE_PARTS = {
    b"word/document.xml": DOCX,
    b"xl/workbook.xml": XLSX,
    b"ppt/presentation.xml": PPTX,
}

# The type an extension names: every format `filetype` knows, the text types,
# and the usual aliases. Plain text is read as Markdown, as the routes do.
EXTENSIONS = {
    **{f".{kind.extension}": kind.mime for kind in filetype.types},
    ".jpeg": "image/jpeg",
    ".tiff": "image/tiff",
    ".md": MARKDOWN,
    ".markdown": MARKDOWN,
    ".txt": MARKDOWN,
    ".html": HTML,
    ".htm": HTML,
}

HTML_START = re.compile(r"\s*<(!doctype\s+html|html)[\s>]", re.IGNORECASE)


class UnsupportedType(ValueError):
    """No registered extractor reads the upload's type."""


class TypeMismatch(UnsupportedType):
    """The file's extension names another type than its content."""


def claimed_type(filename: str | None) -> str | None:
    """The type the file's extension names; None without a known extension."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if "." not in name:
        return None
    return EXTENSIONS.get("." + name.rsplit(".", 1)[1].lower())


def _signature_type(data: bytes) -> str | None:
    """The binary format `data` starts as, or None when no signature matches."""
    mime = filetype.guess_mime(data)
    if mime == ZIP or mime in OFFICE_PARTS.values():
        # filetype reads the first 8 KiB only: a large first entry hides the
        # Office parts from it.
        return next((kind for part, kind in OFFICE_PARTS.items() if part in data), mime)
    return mime


def _text(data: bytes) -> str | None:
    """`data` as UTF-8 text without its byte order mark, or None if not text."""
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def detect_mime(data: bytes, filename: str | None) -> str:
    """The MIME type of `data`, from its content.

    Within text, the extension picks Markdown or HTML; without one, text
    starting as an HTML page is HTML and any other is Markdown. Bytes that are
    neither a known format nor text are `application/octet-stream`. Raises
    TypeMismatch when the extension names another type than the content.
    """
    claimed = claimed_type(filename)
    signature = _signature_type(data)
    if signature not in TEXT_BASED and (text := _text(data)) is not None:
        if claimed in TEXT_TYPES:
            return claimed
        if claimed is None:
            return HTML if HTML_START.match(text) else MARKDOWN
        actual = "UTF-8 text"
    else:
        actual = signature or UNKNOWN
        if claimed in (None, actual):
            return actual
    raise TypeMismatch(f"The file's extension names {claimed}, its content is {actual}")
