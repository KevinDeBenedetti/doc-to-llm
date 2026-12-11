"""The `html` extractor: a web page's main content as blocks (#127).

trafilatura finds the page's main content, leaving out scripts, styles and,
on a page with an article, its navigation, footer and ads (a page with
little else may keep its menu's text), and writes it as Markdown with
headings, lists, tables and code (links and images left out). That
Markdown is evened out (no trailing space, a blank line after a code fence,
a rule under a table's first row) and cut into blocks as the Markdown
extractor cuts them. The page's title, author and date (only one the page
states, none guessed from its text) go to `metadata`. Only the uploaded
bytes are read: no URL is ever fetched.
"""

import hashlib
import re
from typing import BinaryIO

import trafilatura

from src.domain.document import Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.markdown import markdown_blocks

MIME_TYPE = "text/html"
FENCE = "```"
# A cell border: a pipe not escaped as text.
PIPE = re.compile(r"(?<!\\)\|")


def _is_rule(line: str) -> bool:
    return line.startswith("|") and set(line) <= set("|-: ")


def _evened(markdown: str) -> str:
    """trafilatura's Markdown with the fixes the module docstring lists."""
    lines: list[str] = []
    in_code = False
    for line in (line.rstrip() for line in markdown.split("\n")):
        previous = lines[-1] if lines else ""
        if previous == FENCE and not in_code and line:
            lines.append("")  # the fence just closed: the next text is apart
        if (
            line.startswith("|")
            and previous.startswith("|")
            and not in_code
            and (len(lines) < 2 or not lines[-2].startswith("|"))
            and not _is_rule(line)
        ):
            lines.append("|" + "---|" * (len(PIPE.findall(previous)) - 1))
        lines.append(line)
        if line.startswith(FENCE):
            in_code = not in_code
    return "\n".join(lines).strip()


def _metadata(text: str) -> dict[str, str]:
    found = trafilatura.extract_metadata(text, extensive=False)
    if found is None:
        return {}
    values = {"title": found.title, "author": found.author, "date": found.date}
    return {
        key: value.strip() for key, value in values.items() if value and value.strip()
    }


class HtmlExtractor:
    name = "html"
    mime_types = frozenset({MIME_TYPE})

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ExtractionError("The document must be UTF-8 encoded") from None
        try:
            markdown = trafilatura.extract(
                text,
                output_format="markdown",
                include_tables=True,
                include_comments=False,
                include_images=False,
                include_links=False,
            )
            metadata = _metadata(text)
        except Exception:  # noqa: BLE001 - trafilatura and lxml raise many types
            raise ExtractionError("The HTML page could not be read") from None
        source = SourceInfo(
            filename=options.filename or "document.html",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        return Document(
            source=source,
            metadata=metadata,
            blocks=markdown_blocks(_evened(markdown or "")),
        )
