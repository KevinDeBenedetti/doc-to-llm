import asyncio
import io
import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

import main
from src.core.logger import JsonFormatter, RequestIdFilter
from src.services.jobs import JobService


@pytest.fixture
def json_logs():
    """Capture the root logger's lines as the JSON objects stdout would get."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    previous = root.level
    root.setLevel(logging.INFO)
    # The test client logs its own requests, outside any server request.
    yield lambda: [
        line
        for line in map(json.loads, stream.getvalue().splitlines())
        if not line["logger"].startswith("httpx")
    ]
    root.removeHandler(handler)
    root.setLevel(previous)


def test_log_lines_are_json_with_the_standard_fields(json_logs):
    logging.getLogger("x.y").warning("hello %s", "world", extra={"chunk": 3})

    [line] = json_logs()
    assert line["level"] == "WARNING"
    assert line["logger"] == "x.y"
    assert line["msg"] == "hello world"
    assert line["chunk"] == 3
    assert line["request_id"] is None
    assert "ts" in line
    assert "pathname" not in line


def fail():
    raise ValueError("boom")


def test_errors_log_their_traceback_in_one_line(json_logs):
    try:
        fail()
    except ValueError:
        logging.getLogger("x").exception("failed")

    [line] = json_logs()
    assert "ValueError: boom" in line["exc"]


def test_every_line_of_a_request_has_its_request_id(client, ai, json_logs):
    response = client.post(
        "/format/doc/text", json={"content": "Texte", "clean": False}
    )

    request_id = response.headers["X-Request-ID"]
    lines = json_logs()
    assert len(request_id) == 32
    assert len(lines) >= 2
    assert {line["request_id"] for line in lines} == {request_id}


def test_streamed_request_lines_keep_the_request_id(client, ai, json_logs):
    response = client.post(
        "/format/doc/text/stream",
        json={"content": "Texte", "clean": False},
        headers={"X-Request-ID": "trace-42"},
    )

    assert response.headers["X-Request-ID"] == "trace-42"
    assert {line["request_id"] for line in json_logs()} == {"trace-42"}


def test_access_line_has_route_status_and_duration(client, ai, json_logs):
    client.post("/format/doc/text", json={"content": "Texte", "enhance": False})

    access = [line for line in json_logs() if line["logger"] == "access"]
    assert len(access) == 1
    assert access[0]["route"] == "POST /format/doc/text"
    assert access[0]["status"] == 200
    assert access[0]["duration_ms"] >= 0


def start_a_job(client):
    upload = client.post("/documents", files={"file": ("guide.md", b"# Guide")})
    pipeline = {"steps": [], "exports": ["vitepress"]}
    return client.post(
        "/jobs",
        json={"document_id": upload.json()["document_id"], "pipeline": pipeline},
    ).json()["job_id"]


def test_access_line_names_the_route_of_a_path_with_an_id(jobs_client, json_logs):
    job_id = start_a_job(jobs_client)

    jobs_client.get(f"/jobs/{job_id}")
    jobs_client.get(f"/jobs/{job_id}", headers={"X-API-Key": "wrong-key"})

    reads = [
        (line["route"], line["status"])
        for line in json_logs()
        if line["logger"] == "access" and line["route"].startswith("GET")
    ]
    assert reads == [("GET /jobs/{job_id}", 200), ("GET /jobs/{job_id}", 401)]


def test_a_new_job_is_logged_answered_before_it_ends(
    jobs_client, json_logs, monkeypatch
):
    async def slow_job(self, job_id, llm):
        await asyncio.sleep(0.2)
        logging.getLogger("tests.job").info("job ended")

    monkeypatch.setattr(JobService, "run", slow_job)

    start_a_job(jobs_client)

    deadline = time.monotonic() + 5
    while not any(line["msg"] == "job ended" for line in json_logs()):
        assert time.monotonic() < deadline, "the job never ended"
        time.sleep(0.01)
    messages = [line["msg"] for line in json_logs()]
    assert messages.index("POST /jobs 202") < messages.index("job ended")


@pytest.mark.parametrize("given", ["x" * 200, "bad id\nforged line", ""])
def test_unsafe_request_id_is_replaced(client, given):
    response = client.get("/healthz", headers={"X-Request-ID": given})

    assert response.headers["X-Request-ID"] != given
    assert len(response.headers["X-Request-ID"]) == 32


def test_llm_usage_is_logged_with_its_token_fields(client, ai, json_logs):
    client.post("/format/doc/text", json={"content": "Texte", "clean": False})

    [usage] = [line for line in json_logs() if "prompt_tokens" in line]
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (3, 2)
    assert usage["llm_calls"] == 1


def test_document_content_is_never_logged(client, ai, json_logs):
    secret = "Contenu-confidentiel-123"
    client.post("/format/doc/text", json={"content": secret, "clean": False})

    assert secret not in json.dumps(json_logs())


def test_healthz_and_readyz_answer_without_key_or_llm_call(ai):
    with TestClient(main.create_app()) as client:
        client.app.state.llm = ai
        assert client.get("/healthz").json() == {"status": "ok"}
        for _ in range(3):
            response = client.get("/readyz")
            assert response.status_code == 200
            assert response.json() == {"status": "ready", "provider": "healthy"}

    assert ai.health_checks == 1


def test_readyz_reports_an_unhealthy_provider_and_stays_ready(ai):
    ai.healthy = False

    with TestClient(main.create_app()) as client:
        client.app.state.llm = ai
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "provider": "unhealthy"}


def test_readyz_before_startup_is_not_ready():
    response = TestClient(main.create_app()).get("/readyz")

    assert response.status_code == 503
    assert response.json()["code"] == "not_ready"


def test_errors_also_return_the_request_id():
    response = TestClient(main.app).post("/format/doc", headers={"X-API-Key": "bad"})

    assert response.status_code == 401
    assert len(response.headers["X-Request-ID"]) == 32


def test_unexpected_error_gets_a_500_with_its_request_id(json_logs, monkeypatch):
    app = main.create_app()

    @app.get("/boom")
    def boom():
        raise RuntimeError("unexpected")

    response = TestClient(app, raise_server_exceptions=False).get(
        "/boom", headers={"X-Request-ID": "trace-500"}
    )

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "trace-500"
    assert response.json()["code"] == "internal_error"
    [error] = [line for line in json_logs() if line["level"] == "ERROR"]
    assert error["request_id"] == "trace-500"
    assert "RuntimeError: unexpected" in error["exc"]
