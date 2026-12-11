"""The plugin registry: which extractors, processors and exporters exist.

Built-in plugins are listed here, in code (ADR 1, amended): the server is not
an installable package, so entry points wait until third-party plugins exist.
"""

from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel

from src.core.telemetry import TracedProcessor
from src.domain.document import Document
from src.domain.pipeline import PipelineSpec
from src.domain.ports import Exporter, Extractor, Processor, TokenEstimator
from src.exporters.docx import DocxExporter
from src.exporters.html import HtmlExporter
from src.exporters.markdown import MarkdownExporter
from src.exporters.structured import JsonExporter, JsonLinesExporter
from src.exporters.text import PlainTextExporter
from src.exporters.vitepress import VitePressExporter
from src.extractors.docx import DocxExtractor
from src.extractors.html import HtmlExtractor
from src.extractors.markdown import MarkdownExtractor
from src.extractors.pdf import PdfExtractor
from src.extractors.pptx import PptxExtractor
from src.extractors.xlsx import XlsxExtractor
from src.processors.chunk import Chunk
from src.processors.enhance import Enhance
from src.processors.extract import Extract
from src.processors.rewrite import Rewrite
from src.processors.summarize import Summarize
from src.processors.translate import Translate
from src.processors.vitepress_format import VitePressFormat


class UnknownPlugin(LookupError):
    """No registered plugin has that name, format or MIME type."""


class DuplicatePlugin(ValueError):
    """Two plugins of one kind share a name or format."""


def _by_key[T](plugins: Iterable[T], key: str) -> dict[str, T]:
    found: dict[str, T] = {}
    for plugin in plugins:
        name = getattr(plugin, key)
        if name in found:
            raise DuplicatePlugin(f"Two plugins are named {name!r}")
        found[name] = plugin
    return found


class Registry:
    """Plugins by name, kept in the order they were given."""

    def __init__(
        self,
        extractors: Iterable[Extractor],
        processors: Iterable[Processor],
        exporters: Iterable[Exporter],
    ) -> None:
        self.extractors = _by_key(extractors, "name")
        self.processors = _by_key(processors, "name")
        self.exporters = _by_key(exporters, "format")

    def extractor_for(self, mime_type: str) -> Extractor:
        for extractor in self.extractors.values():
            if mime_type in extractor.mime_types:
                return extractor
        raise UnknownPlugin(f"No extractor reads {mime_type!r}")

    def processor(self, name: str) -> Processor:
        try:
            return self.processors[name]
        except KeyError:
            raise UnknownPlugin(f"No processor is named {name!r}") from None

    def exporter(self, export_format: str) -> Exporter:
        try:
            return self.exporters[export_format]
        except KeyError:
            raise UnknownPlugin(f"No exporter writes {export_format!r}") from None

    def estimate_tokens(self, spec: PipelineSpec, doc: Document) -> int:
        """The tokens one run of the pipeline's LLM steps spends, calling nothing.

        Each step that can say (`TokenEstimator`) is estimated on `doc`, the
        extracted document. An approximation: a step after another works on
        that one's output, which formatting or enhancing makes a little longer.
        """
        total = 0
        for step in spec.steps:
            processor = self.processor(step.processor)
            if isinstance(processor, TokenEstimator):
                params = processor.params_model.model_validate(step.params)
                total += processor.estimate_tokens(doc, params)
        return total

    def resolve(self, spec: PipelineSpec) -> list[tuple[Processor, BaseModel]]:
        """Each step's processor with its validated params, before any run.

        Raises UnknownPlugin for a name or format nobody registered, and
        pydantic's ValidationError for params their processor refuses.
        """
        for export_format in spec.exports:
            self.exporter(export_format)
        steps: list[tuple[Processor, BaseModel]] = []
        for step in spec.steps:
            processor = self.processor(step.processor)
            params = processor.params_model.model_validate(step.params)
            steps.append((TracedProcessor(processor), params))
        return steps

    def capabilities(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "extractors": [
                {"name": e.name, "mime_types": sorted(e.mime_types)}
                for e in self.extractors.values()
            ],
            "processors": [
                {"name": p.name, "params": p.params_model.model_json_schema()}
                for p in self.processors.values()
            ],
            "exporters": [
                {"format": e.format, "media_type": e.media_type}
                for e in self.exporters.values()
            ],
        }


PLUGINS = Registry(
    extractors=[
        MarkdownExtractor(),
        PdfExtractor(),
        DocxExtractor(),
        PptxExtractor(),
        XlsxExtractor(),
        HtmlExtractor(),
    ],
    processors=[
        VitePressFormat(),
        Enhance(),
        Translate(),
        Chunk(),
        Summarize(),
        Rewrite(),
        Extract(),
    ],
    exporters=[
        VitePressExporter(),
        MarkdownExporter(),
        PlainTextExporter(),
        JsonExporter(),
        JsonLinesExporter(),
        HtmlExporter(),
        DocxExporter(),
    ],
)
