"""Run a pipeline on a Markdown text, the way the routes do (ADR 1).

The text goes through the `markdown` extractor, then the steps of the spec
from the plugin registry. The format pipeline of the `/format` routes is one
such spec, wrapped in the progress events and result they have always had.
"""

import asyncio
import io
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import asdict, dataclass, field

from src.core.config import settings
from src.core.plugins import PLUGINS
from src.domain.document import Document
from src.domain.pipeline import PipelineSpec, run_steps
from src.domain.ports import (
    Artifact,
    ChatModel,
    Emit,
    Event,
    ExtractOptions,
    RunContext,
    ignore_event,
)
from src.extractors.markdown import MIME_TYPE
from src.services.usage import TokenUsage
from src.services.vitepress import (
    DEFAULT_LANGUAGE,
    ENHANCE_PROMPT,
    extract_sections,
    progress_event,
)


@dataclass
class FormatResult:
    formatted_content: str
    summary: str
    word_count: int
    sections: list[str]
    warnings: list[str] = field(default_factory=list)
    # A TokenUsage as a dict, so the result travels in the progress events.
    usage: dict[str, int] = field(default_factory=lambda: asdict(TokenUsage()))
    # The prompt that enhanced the document, `<name>/<version>`; None without AI.
    prompt: str | None = None


async def markdown_document(content: str, filename: str | None = None) -> Document:
    """`content` read by the Markdown extractor, as an upload of `filename`."""
    return await PLUGINS.extractor_for(MIME_TYPE).extract(
        io.BytesIO(content.encode("utf-8")), ExtractOptions(filename=filename)
    )


async def run_markdown_pipeline(
    spec: PipelineSpec,
    content: str,
    llm: ChatModel,
    emit: Emit = ignore_event,
    filename: str | None = None,
) -> Artifact:
    """Extract `content` as Markdown and run the spec's steps on it.

    The spec is resolved first, so an unknown plugin or invalid params fail
    before any LLM call.
    """
    steps = PLUGINS.resolve(spec)
    doc = await PLUGINS.extractor_for(MIME_TYPE).extract(
        io.BytesIO(content.encode("utf-8")), ExtractOptions(filename=filename)
    )
    return await run_steps(
        steps,
        doc,
        RunContext(llm=llm, emit=emit, llm_concurrency=settings.llm_concurrency),
    )


def export_text(artifact: Artifact, export_format: str) -> str:
    """The artifact written by a text exporter."""
    output = PLUGINS.exporter(export_format).export(artifact)
    if not isinstance(output, bytes):
        raise TypeError(f"The {export_format} exporter streams; read it as a stream")
    return output.decode("utf-8")


def format_spec(clean: bool, enhance: bool, language: str) -> PipelineSpec:
    """The steps of the `/format` routes: cleaning, then enhancement."""
    steps = []
    if clean:
        steps.append(
            {"processor": "vitepress-format", "params": {"language": language}}
        )
    if enhance:
        steps.append({"processor": "enhance", "params": {"language": language}})
    return PipelineSpec.model_validate({"steps": steps, "exports": ["vitepress"]})


async def iter_format_document(
    service: ChatModel,
    content: str,
    clean: bool = True,
    enhance: bool = True,
    language: str = DEFAULT_LANGUAGE,
) -> AsyncGenerator[dict]:
    """Run the format pipeline, yielding a progress event after each step.

    The last event has the status "completed" and carries the result. Every
    `/format` route runs this one pipeline: the streaming ones forward the
    events, the others keep the result (see `format_document`). Closing the
    generator (a client that leaves) cancels the steps still running.
    """
    model_name = settings.openai_model or "AI"
    yield progress_event(
        "start", 0, f"Début du traitement du document avec {model_name}..."
    )

    events: asyncio.Queue[Event | None] = asyncio.Queue()

    async def run_steps_reporting_events() -> Artifact:
        try:
            return await run_markdown_pipeline(
                format_spec(clean, enhance, language), content, service, events.put
            )
        finally:
            events.put_nowait(None)

    task = asyncio.create_task(run_steps_reporting_events())
    try:
        while (event := await events.get()) is not None:
            yield event
        artifact = await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    yield progress_event("finalizing", 90, "Finalisation du document...")

    content = export_text(artifact, "vitepress")
    sections = extract_sections(content)
    word_count = len(content.split())
    result = FormatResult(
        formatted_content=content,
        summary=f"Document formaté avec {model_name}: {len(sections)} sections et {word_count} mots",
        word_count=word_count,
        sections=sections,
        warnings=artifact.warnings,
        usage=asdict(TokenUsage.from_counts(artifact.usage)),
        prompt=ENHANCE_PROMPT.id if enhance else None,
    )
    yield progress_event(
        "completed", 100, "Traitement terminé avec succès", result=asdict(result)
    )


async def format_document(
    service: ChatModel,
    content: str,
    clean: bool = True,
    enhance: bool = True,
    language: str = DEFAULT_LANGUAGE,
) -> FormatResult:
    """Run the format pipeline and return its result."""
    async for event in iter_format_document(service, content, clean, enhance, language):
        if event["status"] == "completed":
            return FormatResult(**event["result"])
    raise RuntimeError("Format pipeline ended without a result")
