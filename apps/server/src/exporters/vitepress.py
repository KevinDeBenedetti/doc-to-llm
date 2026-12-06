"""The `vitepress` exporter: the document as UTF-8 Markdown."""

from src.domain.ports import Artifact


class VitePressExporter:
    format = "vitepress"
    media_type = "text/markdown; charset=utf-8"

    def export(self, artifact: Artifact) -> bytes:
        if artifact.document is None:
            raise ValueError("The vitepress export needs a document")
        return artifact.document.to_markdown().encode("utf-8")
