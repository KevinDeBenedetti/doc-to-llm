"""The `markdown` exporter: the document as UTF-8 Markdown."""

from src.domain.document import Document
from src.domain.ports import Artifact


def require_document(artifact: Artifact, export_format: str) -> Document:
    """The artifact's document; a ValueError when a step only derived data."""
    if artifact.document is None:
        raise ValueError(f"The {export_format} export needs a document")
    return artifact.document


class MarkdownExporter:
    format = "markdown"
    media_type = "text/markdown; charset=utf-8"

    def export(self, artifact: Artifact) -> bytes:
        return require_document(artifact, self.format).to_markdown().encode("utf-8")
