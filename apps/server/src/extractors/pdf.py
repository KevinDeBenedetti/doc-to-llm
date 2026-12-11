"""The `pdf` extractor: a PDF's text layer as headings, paragraphs and tables.

Words come with their font size: the most common size, by characters, is the
body text's, and a line set larger is a heading, its level the rank of its
size among the headings' (largest first). Lines close together make one
paragraph. A ruled table becomes a Markdown table, and its words stay out of
the paragraphs. Every block keeps its page and box. A page without a text
layer (a scan) gives no block: OCR is another extractor's job.

The text is Markdown-escaped, so a line that reads `# title` or `<b>` stays
text in every export. Not handled: several columns (lines at one height are
read across them) and rotated pages.
"""

import hashlib
import io
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, BinaryIO

import pdfplumber

from src.core.config import settings
from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.markup import escape, markdown_table

MIME_TYPE = "application/pdf"
# Larger than the body text by this many points: a heading.
HEADING_MARGIN = 0.5
# A gap between lines wider than this share of the line's height ends a
# paragraph.
PARAGRAPH_GAP = 0.8

Box = tuple[float, float, float, float]


@dataclass
class _Line:
    page: int
    words: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        """The words left to right; touching ones (a drop cap) join up."""
        parts: list[str] = []
        previous: dict[str, Any] | None = None
        for word in sorted(self.words, key=_left):
            if previous is not None and float(word["x0"]) - float(previous["x1"]) > 1:
                parts.append(" ")
            parts.append(word["text"])
            previous = word
        return "".join(parts)

    @property
    def size(self) -> float:
        """The size of most of the line's characters: a drop cap, a raised
        marker or a bold lead-in does not make it a heading."""
        sizes: Counter[float] = Counter()
        for word in self.words:
            sizes[round(float(word["size"]), 1)] += len(word["text"])
        return sizes.most_common(1)[0][0]

    @property
    def box(self) -> Box:
        return _union(_box(word) for word in self.words)


def _left(word: dict[str, Any]) -> float:
    return float(word["x0"])


def _box(item: dict[str, Any]) -> Box:
    return (
        float(item["x0"]),
        float(item["top"]),
        float(item["x1"]),
        float(item["bottom"]),
    )


def _union(boxes: Iterable[Box]) -> Box:
    x0s, tops, x1s, bottoms = zip(*boxes, strict=True)
    return (min(x0s), min(tops), max(x1s), max(bottoms))


def _inside(word: dict[str, Any], box: Box) -> bool:
    x = (float(word["x0"]) + float(word["x1"])) / 2
    y = (float(word["top"]) + float(word["bottom"])) / 2
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _lines(words: list[dict[str, Any]], page: int) -> list[_Line]:
    """Words into lines: a word whose middle is within a line's height joins it."""
    lines: list[_Line] = []
    for word in sorted(words, key=lambda w: (float(w["top"]), float(w["x0"]))):
        last = lines[-1] if lines else None
        middle = (float(word["top"]) + float(word["bottom"])) / 2
        if last and last.box[1] <= middle <= last.box[3]:
            last.words.append(word)
        else:
            lines.append(_Line(page, [word]))
    return lines


def _body_size(lines: list[_Line]) -> float:
    sizes: Counter[float] = Counter()
    for line in lines:
        sizes[line.size] += len(line.text)
    return sizes.most_common(1)[0][0] if sizes else 0.0


def _text_blocks(
    lines: list[_Line], body: float, levels: dict[float, int]
) -> list[Block]:
    """Runs of lines as headings and paragraphs: one block per run."""
    blocks: list[Block] = []
    run: list[_Line] = []

    def close() -> None:
        if not run:
            return
        heading = run[0].size > body + HEADING_MARGIN
        blocks.append(
            Block(
                kind="heading" if heading else "paragraph",
                text=escape(" ".join(line.text for line in run)),
                level=levels[run[0].size] if heading else None,
                page=run[0].page,
                bbox=_union(line.box for line in run),
            )
        )
        run.clear()

    for line in lines:
        if run:
            previous = run[-1]
            gap = line.box[1] - previous.box[3]
            height = previous.box[3] - previous.box[1]
            if line.size != previous.size or gap > height * PARAGRAPH_GAP:
                close()
        run.append(line)
    close()
    return blocks


class PdfExtractor:
    name = "pdf"
    mime_types = frozenset({MIME_TYPE})

    def __init__(self, max_pages: int | None = None) -> None:
        # None reads MAX_PDF_PAGES when a file is extracted.
        self.max_pages = max_pages

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        limit = settings.max_pdf_pages if self.max_pages is None else self.max_pages
        try:
            pages, blocks = _read(raw, limit)
        except ExtractionError:
            raise
        except Exception:  # noqa: BLE001 - pdfminer raises many types for a bad file
            raise ExtractionError("The PDF could not be read") from None
        source = SourceInfo(
            filename=options.filename or "document.pdf",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
            pages=pages or None,
        )
        return Document(source=source, blocks=blocks)


def _read(raw: bytes, max_pages: int) -> tuple[int, list[Block]]:
    """The page count and blocks of a PDF; the count is checked first."""
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        pages = len(pdf.pages)
        if pages > max_pages:
            raise ExtractionError(f"The PDF has more than {max_pages} pages")
        return pages, _blocks(pdf.pages)


def _blocks(pages: list[Any]) -> list[Block]:
    """The blocks of every page, in reading order: top to bottom per page."""
    tables: list[list[Block]] = []
    lines: list[list[_Line]] = []
    for number, page in enumerate(pages, start=1):
        found = [
            (table, rows)
            for table in page.find_tables()
            if (rows := table.extract()) and len(rows) > 1
        ]
        tables.append(
            [
                Block(
                    kind="table",
                    text=markdown_table(rows),
                    page=number,
                    bbox=tuple(float(v) for v in table.bbox),
                )
                for table, rows in found
            ]
        )
        words = [
            word
            for word in page.extract_words(extra_attrs=["size"])
            if not any(_inside(word, tuple(table.bbox)) for table, _ in found)
        ]
        lines.append(_lines(words, number))
        # The layout of a page read is no longer needed: free it on long files.
        page.close()
    body = _body_size([line for page_lines in lines for line in page_lines])
    heading_sizes = sorted(
        {
            line.size
            for page_lines in lines
            for line in page_lines
            if line.size > body + HEADING_MARGIN
        },
        reverse=True,
    )
    levels = {size: min(rank, 6) for rank, size in enumerate(heading_sizes, start=1)}
    blocks: list[Block] = []
    for page_tables, page_lines in zip(tables, lines, strict=True):
        page_blocks = _text_blocks(page_lines, body, levels) + page_tables
        blocks += sorted(
            page_blocks, key=lambda block: block.bbox[1] if block.bbox else 0
        )
    return blocks
