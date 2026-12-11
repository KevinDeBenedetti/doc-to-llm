"""Tracing with OpenTelemetry (#141), read through the SDK's in-memory exporter."""

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from tests.conftest import API_KEY, FakeAIService

ENDPOINT = "http://collector.example.com:4318"
# Text of the uploaded document, which no span may carry.
SECRET_TEXT = "Le texte privé du document"


@pytest.fixture
def traced(monkeypatch, tmp_path):
    """A fresh app traced into memory, its LLM faked: (client, exporter, fake)."""
    import main
    from src.core import telemetry
    from src.core.config import settings
    from src.routes.deps import get_llm_service

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    exporter = InMemorySpanExporter()
    app = main.create_app()
    fake = FakeAIService()
    app.dependency_overrides[get_llm_service] = lambda: fake
    provider = telemetry.setup_telemetry(
        app, ENDPOINT, exporter, SimpleSpanProcessor, InMemoryMetricReader()
    )
    assert provider is not None
    try:
        with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
            yield client, exporter, fake
    finally:
        telemetry.shutdown_telemetry(app)


def translate(client, content):
    return client.post(
        "/translate-file",
        files={"file": ("doc.md", content.encode(), "text/markdown")},
        data={"source_language": "fr", "target_language": "en"},
    )


def by_name(spans, name):
    return [span for span in spans if span.name == name]


def test_a_translation_traces_its_step_and_each_llm_call(traced):
    client, exporter, fake = traced
    content = "# Un\n\n" + SECRET_TEXT + "\n"

    assert translate(client, content).status_code == 200

    spans = exporter.get_finished_spans()
    [server] = by_name(spans, "POST /translate-file")
    [step] = by_name(spans, "step translate")
    calls = by_name(spans, "chat")
    assert len(calls) == len(fake.chunks) >= 1
    assert step.parent.span_id == server.context.span_id
    assert {call.parent.span_id for call in calls} == {step.context.span_id}
    assert step.attributes["doc_to_llm.processor"] == "translate"
    assert step.attributes["doc_to_llm.warnings"] == 0
    assert step.attributes["doc_to_llm.usage.input_tokens"] == 3 * len(calls)
    assert step.attributes["doc_to_llm.usage.output_tokens"] == 2 * len(calls)
    call = calls[0]
    assert call.attributes["gen_ai.operation.name"] == "chat"
    assert call.attributes["gen_ai.request.model"] == "test-model"
    assert call.attributes["doc_to_llm.prompt.id"].startswith("translate")
    assert call.attributes["gen_ai.usage.input_tokens"] == 3
    assert call.attributes["gen_ai.usage.output_tokens"] == 2
    assert call.attributes["gen_ai.response.finish_reasons"] == ("stop",)


def test_no_span_holds_the_document_text_or_the_api_key(traced):
    client, exporter, _ = traced

    translate(client, "# Un\n\n" + SECRET_TEXT + "\n")

    from src.core.security import key_digest

    spans = exporter.get_finished_spans()
    [server] = by_name(spans, "POST /translate-file")
    assert server.attributes["doc_to_llm.caller"] == key_digest(API_KEY)
    for span in spans:
        values = [span.name, *map(str, (span.attributes or {}).values())]
        for event in span.events:
            values += map(str, (event.attributes or {}).values())
        assert not any(SECRET_TEXT in value for value in values), span.name
        assert not any(value == API_KEY for value in values), span.name


def test_a_job_is_a_root_span_holding_its_steps(traced):
    client, exporter, _ = traced
    from tests.test_jobs import finished

    upload = client.post(
        "/documents", files={"file": ("doc.md", b"# Un\n\nDeux.\n", "text/markdown")}
    )
    started = client.post(
        "/jobs",
        json={
            "document_id": upload.json()["document_id"],
            "pipeline": {"steps": [{"processor": "chunk"}], "exports": ["jsonl"]},
        },
    )
    job_id = started.json()["job_id"]
    assert finished(client, job_id)["status"] == "succeeded"

    spans = exporter.get_finished_spans()
    [job] = by_name(spans, "job")
    [step] = by_name(spans, "step chunk")
    [request] = by_name(spans, "POST /jobs")
    assert job.parent is None
    assert [link.context.span_id for link in job.links] == [request.context.span_id]
    assert job.attributes["doc_to_llm.job.id"] == job_id
    assert step.parent.span_id == job.context.span_id


def test_health_probes_make_no_span(traced):
    client, exporter, fake = traced
    # Readiness asks the lifespan's client, which would reach the network.
    client.app.state.llm = fake

    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200

    assert exporter.get_finished_spans() == ()


def test_a_failed_llm_call_marks_its_span_without_the_provider_text(traced):
    client, exporter, fake = traced
    fake.error = RuntimeError("provider said: " + SECRET_TEXT)

    translate(client, "# Un\n\nFAIL here\n")

    [call] = by_name(exporter.get_finished_spans(), "chat")
    assert call.status.status_code.name == "ERROR"
    assert call.status.description == "RuntimeError"
    assert call.attributes["gen_ai.request.model"] == "test-model"
    assert call.events == ()


def test_an_unhandled_error_leaves_its_message_out_of_the_server_span(
    traced, monkeypatch
):
    client, exporter, _ = traced
    from src.processors.translate import Translate

    async def broken(self, doc, params, ctx):
        raise ValueError("cannot read: " + SECRET_TEXT)

    monkeypatch.setattr(Translate, "run", broken)
    quiet = TestClient(
        client.app, headers={"X-API-Key": API_KEY}, raise_server_exceptions=False
    )

    assert translate(quiet, "# Un\n\nDeux.\n").status_code == 500

    spans = exporter.get_finished_spans()
    [server] = by_name(spans, "POST /translate-file")
    assert server.status.status_code.name == "ERROR"
    assert server.status.description in (None, "ValueError")
    assert server.events == ()
    [step] = by_name(spans, "step translate")
    assert step.status.description == "ValueError"


def test_nothing_is_set_up_without_an_endpoint(monkeypatch):
    import main
    from src.core import telemetry

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    app = main.create_app()

    assert telemetry.setup_telemetry(app, None) is None
    assert not getattr(app, "_is_instrumented_by_opentelemetry", False)
    assert telemetry.tracer().start_span("x").is_recording() is False


def test_the_export_drops_what_an_exception_could_quote():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import Status, StatusCode

    from src.core.telemetry import RedactingExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RedactingExporter(exporter)))
    span = provider.get_tracer("test").start_span("request")
    span.add_event("retry", {"attempt": 2})
    span.record_exception(ValueError(SECRET_TEXT))
    span.set_status(Status(StatusCode.ERROR, "ValueError: " + SECRET_TEXT))
    span.end()

    [exported] = exporter.get_finished_spans()
    assert [event.name for event in exported.events] == ["retry"]
    assert exported.status.description == "ValueError"
