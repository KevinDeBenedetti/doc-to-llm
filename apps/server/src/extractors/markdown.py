"""The `markdown` extractor: Markdown text into blocks that render back as is."""

import hashlib
from typing import BinaryIO

from src.domain.document import Document, SourceInfo
from src.domain.ports import ExtractionError, ExtractOptions
from src.markdown.structure import markdown_blocks, normalize_newlines

MIME_TYPE = "text/markdown"


def markdown_document(text: str, source: SourceInfo) -> Document:
    """A document of `text`'s blocks, for a step that works on Markdown."""
    return Document(source=source, blocks=markdown_blocks(text))


class MarkdownExtractor:
    name = "markdown"
    mime_types = frozenset({MIME_TYPE})

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document:
        raw = data.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ExtractionError("The document must be UTF-8 encoded") from None
        text = normalize_newlines(text)
        source = SourceInfo(
            filename=options.filename or "document.md",
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        return markdown_document(text, source)
