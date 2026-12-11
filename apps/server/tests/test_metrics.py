"""Metrics with OpenTelemetry (#142), read through the SDK's in-memory reader."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from src.core.security import key_digest
from tests.conftest import API_KEY, FakeAIService
from tests.test_jobs import finished, start_job

ENDPOINT = "http://collector.example.com:4318"


@pytest.fixture
def measured(monkeypatch, tmp_path):
    """A fresh app measured into memory, its LLM faked: (client, reader)."""
    import main
    from src.core import telemetry
    from src.core.config import settings
    from src.routes.deps import get_llm_service

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "llm_prices", {})
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    reader = InMemoryMetricReader()
    app = main.create_app()
    app.dependency_overrides[get_llm_service] = lambda: FakeAIService()
    telemetry.setup_telemetry(
        app, ENDPOINT, InMemorySpanExporter(), SimpleSpanProcessor, reader
    )
    try:
        with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
            yield client, reader
    finally:
        telemetry.shutdown_telemetry(app)


def points(reader, name):
    """The data points of metric `name`, as (attributes, value or count)."""
    data = reader.get_metrics_data()
    found = []
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == name:
                    for point in metric.data.data_points:
                        value = getattr(point, "value", None)
                        found.append(
                            (
                                dict(point.attributes),
                                point.count if value is None else value,
                            )
                        )
    return found


def metric_names(reader):
    data = reader.get_metrics_data()
    return {
        metric.name
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def translated_job(client):
    document = client.post(
        "/documents",
        files={"file": ("doc.md", b"# Un\n\nDu texte.", "text/markdown")},
    ).json()["document_id"]
    steps = [
        {
            "processor": "translate",
            "params": {"source_language": "fr", "target_language": "en"},
        }
    ]
    job = finished(client, start_job(client, document, steps).json()["job_id"])
    assert job["status"] == "succeeded"
    return job


def test_a_request_records_its_duration(measured):
    client, reader = measured

    assert client.get("/capabilities").status_code == 200

    durations = [
        (attrs, count)
        for name in metric_names(reader)
        if name.startswith("http.server") and name.endswith("duration")
        for attrs, count in points(reader, name)
    ]
    assert [
        count
        for attrs, count in durations
        if attrs.get("http.target") == "/capabilities"
    ] == [1]


def test_an_error_counts_under_its_code(measured):
    client, reader = measured

    client.get("/capabilities", headers={"X-API-Key": "wrong"})
    client.get("/jobs/missing")

    counts = {
        attrs["doc_to_llm.error.code"]: value
        for attrs, value in points(reader, "doc_to_llm.errors")
    }
    assert counts == {"invalid_api_key": 1, "job_not_found": 1}


def test_a_job_counts_its_tokens_by_model_and_key_and_times_its_steps(measured):
    client, reader = measured

    translated_job(client)

    tokens = points(reader, "doc_to_llm.llm.tokens")
    by_type = {attrs["gen_ai.token.type"]: value for attrs, value in tokens}
    assert by_type == {"input": 3, "output": 2}
    for attrs, _ in tokens:
        assert attrs["gen_ai.request.model"] == "test-model"
        assert attrs["doc_to_llm.caller"] == key_digest(API_KEY)
        assert attrs["doc_to_llm.prompt.id"].startswith("translate")
    assert points(reader, "doc_to_llm.llm.cost") == []
    [(step, count)] = points(reader, "doc_to_llm.step.duration")
    assert (step["doc_to_llm.processor"], count) == ("translate", 1)
    [(job, count)] = points(reader, "doc_to_llm.job.duration")
    assert (job["doc_to_llm.job.status"], count) == ("succeeded", 1)
    assert job["doc_to_llm.pipeline"] == "translate"


def test_a_job_counts_its_cost_when_prices_are_set(measured, monkeypatch):
    from src.core.config import LlmPrice, settings

    client, reader = measured
    monkeypatch.setattr(
        settings,
        "llm_prices",
        {"test-model": LlmPrice(prompt=2_000_000, completion=5_000_000)},
    )

    translated_job(client)

    [(attrs, cost)] = points(reader, "doc_to_llm.llm.cost")
    # 3 prompt tokens at 2 a token, 2 completion tokens at 5 a token.
    assert cost == pytest.approx(3 * 2 + 2 * 5)
    assert attrs["gen_ai.request.model"] == "test-model"
    assert attrs["doc_to_llm.caller"] == key_digest(API_KEY)


def test_prices_are_read_from_json(monkeypatch):
    from src.core.config import Settings

    monkeypatch.setenv("LLM_PRICES", '{"m": {"prompt": 2.5, "completion": 10}}')

    prices = Settings().llm_prices

    assert (prices["m"].prompt, prices["m"].completion) == (2.5, 10)


def test_a_requeued_attempt_is_timed_as_requeued(monkeypatch, tmp_path):
    from opentelemetry.sdk.metrics import MeterProvider

    from src.core import telemetry
    from src.services.openai import ProviderUnavailable
    from tests.test_job_recovery import Flaky, service_with, submitted, until_finished

    reader = InMemoryMetricReader()
    meters = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(telemetry, "_instruments", telemetry._instruments_of(meters))
    flaky = Flaky(ProviderUnavailable("down"))

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            service.start(job.id, llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    assert asyncio.run(scenario()).status == "succeeded"

    statuses = {
        attrs["doc_to_llm.job.status"]: count
        for attrs, count in points(reader, "doc_to_llm.job.duration")
    }
    assert statuses == {"requeued": 1, "succeeded": 1}


def test_an_infinite_price_is_refused():
    from pydantic import ValidationError

    from src.core.config import LlmPrice

    with pytest.raises(ValidationError):
        LlmPrice(prompt=float("inf"), completion=1)
