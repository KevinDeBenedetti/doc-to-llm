"""The `vitepress` exporter: the `markdown` export, under the name it had first."""

from src.exporters.markdown import MarkdownExporter


class VitePressExporter(MarkdownExporter):
    format = "vitepress"
