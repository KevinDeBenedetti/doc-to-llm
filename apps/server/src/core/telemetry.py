"""Tracing (#141) and metrics (#142) with OpenTelemetry, exported over OTLP/HTTP.

On only when OTEL_EXPORTER_OTLP_ENDPOINT is set; the standard OTEL_*
variables configure the exporters, and OTEL_SERVICE_NAME the service name
(`doc-to-llm` without it). Off, every span and measurement here is a no-op.

A request makes a server span; a job a `job` span; each pipeline step a
`step <processor>` span; each LLM call a `chat` span. Spans carry names,
counts, models and prompt ids, never a document's text, a prompt's text or
an API key: a caller appears as its key digest.

Metrics: request durations (the FastAPI instrumentation's `http.server.*`);
`doc_to_llm.errors`, error responses by code; `doc_to_llm.job.duration`, each
attempt by how it ended and the pipeline's processors, and
`doc_to_llm.step.duration` by processor, in seconds;
`doc_to_llm.llm.tokens` by token type, model, prompt id and caller; and
`doc_to_llm.llm.cost`, in the currency of LLM_PRICES, for a priced model only
(priced by the model asked for, not the dated name a provider may answer with).
"""

import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
    OTLPMetricExporter,
)
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.metrics import Counter, Histogram
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Status, StatusCode, Tracer
from pydantic import BaseModel

from src.core.config import settings
from src.domain.document import Document
from src.domain.ports import Artifact, ChatModel, Processor, RunContext

# The provider of setup_telemetry; None leaves every span a no-op.
_provider: TracerProvider | None = None
# The meter provider and its instruments; None leaves every measurement out.
_meters: MeterProvider | None = None


@dataclass(frozen=True)
class Instruments:
    errors: Counter
    jobs: Histogram
    steps: Histogram
    tokens: Counter
    cost: Counter


_instruments: Instruments | None = None
# The key digest of the request or job being served, for the token metrics.
_caller: ContextVar[str] = ContextVar("doc_to_llm_caller", default="")

# Probes answer often and say nothing about the work.
EXCLUDED_URLS = "/healthz,/readyz"
# Never written into a span, even when header capture is turned on.
SANITIZED_HEADERS = ["x-api-key", "authorization", "cookie"]


class RedactingExporter(SpanExporter):
    """Exports spans without what an exception could quote.

    The FastAPI instrumentation records an unhandled exception on the server
    span: its message and stack trace, which may hold a document's text. Here
    the `exception` events go, and a status description keeps the type alone.
    """

    def __init__(self, exporter: SpanExporter) -> None:
        self.exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self.exporter.export([redacted(span) for span in spans])

    def shutdown(self) -> None:
        self.exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.exporter.force_flush(timeout_millis)


def redacted(span: ReadableSpan) -> ReadableSpan:
    events = [event for event in span.events if event.name != "exception"]
    status = span.status
    if status.description:
        status = Status(status.status_code, status.description.split(":", 1)[0])
    if len(events) == len(span.events) and status is span.status:
        return span
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=span.attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def _instruments_of(meters: MeterProvider) -> Instruments:
    meter = meters.get_meter("doc-to-llm")
    return Instruments(
        errors=meter.create_counter(
            "doc_to_llm.errors", unit="{response}", description="Error responses"
        ),
        jobs=meter.create_histogram(
            "doc_to_llm.job.duration", unit="s", description="Job attempts"
        ),
        steps=meter.create_histogram(
            "doc_to_llm.step.duration", unit="s", description="Pipeline steps"
        ),
        tokens=meter.create_counter(
            "doc_to_llm.llm.tokens", unit="{token}", description="LLM tokens"
        ),
        cost=meter.create_counter(
            "doc_to_llm.llm.cost", description="LLM cost, from LLM_PRICES"
        ),
    )


def setup_telemetry(
    app: FastAPI,
    endpoint: str | None,
    exporter: SpanExporter | None = None,
    processor: Callable[[SpanExporter], SpanProcessor] = BatchSpanProcessor,
    reader: MetricReader | None = None,
) -> TracerProvider | None:
    """Trace and measure `app` and outgoing httpx calls when `endpoint` is set.

    Spans go through RedactingExporter to `exporter`, OTLP by default (the
    tests export to memory, through a SimpleSpanProcessor); metrics to
    `reader`, by default one exporting over OTLP every minute (the SDK's
    OTEL_METRIC_EXPORT_INTERVAL). Returns the tracer provider, or None off.
    """
    global _provider, _meters, _instruments
    if not endpoint:
        return None
    service = os.environ.get("OTEL_SERVICE_NAME") or "doc-to-llm"
    resource = Resource.create({SERVICE_NAME: service})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        processor(RedactingExporter(exporter or OTLPSpanExporter()))
    )
    meters = MeterProvider(
        resource=resource,
        metric_readers=[reader or PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        meter_provider=meters,
        excluded_urls=EXCLUDED_URLS,
        exclude_spans=["receive", "send"],
        http_capture_headers_sanitize_fields=SANITIZED_HEADERS,
    )
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    _provider, _meters, _instruments = provider, meters, _instruments_of(meters)
    return provider


def shutdown_telemetry(app: FastAPI) -> None:
    """Undo setup_telemetry: export what is left, remove the instrumentation."""
    global _provider, _meters, _instruments
    FastAPIInstrumentor.uninstrument_app(app)
    HTTPXClientInstrumentor().uninstrument()
    if _provider is not None:
        _provider.shutdown()
        _provider = None
    if _meters is not None:
        _meters.shutdown()
        _meters, _instruments = None, None


def count_error(code: str, status_code: int) -> None:
    """Count an error response under its stable code."""
    if _instruments is not None:
        _instruments.errors.add(
            1,
            {"doc_to_llm.error.code": code, "http.response.status_code": status_code},
        )


def record_job(seconds: float, status: str, pipeline: str) -> None:
    """Record how long a job attempt ran and how it ended.

    `status`: succeeded, failed, requeued (an unavailable provider) or lost
    (another process took the job over); `pipeline`, its processors' names.
    """
    if _instruments is not None:
        _instruments.jobs.record(
            seconds, {"doc_to_llm.job.status": status, "doc_to_llm.pipeline": pipeline}
        )


def flush_telemetry() -> None:
    """Export the spans and measurements not exported yet."""
    if _provider is not None:
        _provider.force_flush()
    if _meters is not None:
        _meters.force_flush()


def _record_tokens(model: str, prompt_id: str, usage: dict[str, Any]) -> None:
    if _instruments is None:
        return
    attributes = {
        "gen_ai.request.model": model,
        "doc_to_llm.prompt.id": prompt_id,
        "doc_to_llm.caller": _caller.get(),
    }
    prompt = usage.get("prompt_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    _instruments.tokens.add(prompt, {**attributes, "gen_ai.token.type": "input"})
    _instruments.tokens.add(completion, {**attributes, "gen_ai.token.type": "output"})
    price = settings.llm_prices.get(model)
    if price is not None:
        _instruments.cost.add(price.cost(prompt, completion), attributes)


def tracer() -> Tracer:
    return trace.get_tracer("doc-to-llm", tracer_provider=_provider)


def mark_caller(digest: str) -> None:
    """Name the caller of the current request by its key digest."""
    trace.get_current_span().set_attribute("doc_to_llm.caller", digest)
    _caller.set(digest)


@contextmanager
def job_span(job_id: str, caller: str) -> Iterator[None]:
    """The root span of a job's own trace, linked to the request that made it.

    The job outlives that request, whose span has ended: it is no parent.
    `caller`, the owner's key digest, names who spends the job's tokens.
    """
    request = trace.get_current_span().get_span_context()
    links = [trace.Link(request)] if request.is_valid else []
    token = _caller.set(caller)
    try:
        with _span("job", {"doc_to_llm.job.id": job_id}, Context(), links):
            yield
    finally:
        _caller.reset(token)


@contextmanager
def _span(
    name: str,
    attributes: dict[str, Any],
    context: Context | None = None,
    links: list[trace.Link] | None = None,
) -> Iterator[trace.Span]:
    """A span that records a failure by its type alone.

    An exception's message or cause may quote the provider or the document,
    so neither is written.
    """
    with tracer().start_as_current_span(
        name,
        context=context,
        attributes=attributes,
        links=links,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except BaseException as error:
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


class TracedProcessor:
    """A processor whose every run is a `step <name>` span."""

    def __init__(self, processor: Processor) -> None:
        self.processor = processor
        self.name = processor.name
        self.params_model = processor.params_model

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        started = time.monotonic()
        with _span(f"step {self.name}", {"doc_to_llm.processor": self.name}) as span:
            try:
                artifact = await self.processor.run(doc, params, ctx)
            finally:
                if _instruments is not None:
                    _instruments.steps.record(
                        time.monotonic() - started, {"doc_to_llm.processor": self.name}
                    )
            span.set_attributes(
                {
                    "doc_to_llm.warnings": len(artifact.warnings),
                    "doc_to_llm.usage.input_tokens": artifact.usage.get(
                        "prompt_tokens", 0
                    ),
                    "doc_to_llm.usage.output_tokens": artifact.usage.get(
                        "completion_tokens", 0
                    ),
                }
            )
            return artifact


async def traced_completion(
    llm: ChatModel, prompt_id: str, messages: Any, **kwargs: Any
) -> dict[str, Any]:
    """`llm.chat_completion` in a `chat` span: model, prompt id, tokens, finish.

    Its tokens, and their cost for a model LLM_PRICES prices, are counted too.
    """
    # No `model` asks for the configured one.
    model = kwargs.get("model") or settings.openai_model or ""
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "doc_to_llm.prompt.id": prompt_id,
        "gen_ai.request.model": model,
    }
    with _span("chat", attributes) as span:
        response = await llm.chat_completion(messages=messages, **kwargs)
        usage = response.get("usage") or {}
        _record_tokens(model, prompt_id, usage)
        span.set_attributes(
            {
                key: value
                for key, value in {
                    "gen_ai.response.model": response.get("model"),
                    "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
                    "gen_ai.usage.output_tokens": usage.get("completion_tokens"),
                    "gen_ai.response.finish_reasons": tuple(
                        choice.get("finish_reason") or ""
                        for choice in response.get("choices") or []
                    ),
                }.items()
                if value is not None
            }
        )
        return response
