"""Uploads and background jobs, through the routes (#86)."""

import asyncio
import hashlib
import json
import time

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select

from src.core.plugins import Registry, UnknownPlugin
from src.domain.pipeline import PipelineSpec, Step
from src.domain.ports import Artifact, ExtractionError
from src.extractors.detect import TypeMismatch
from src.extractors.markdown import MarkdownExtractor
from src.services.files import FileStore
from src.services.job_store import JobStore, documents, jobs
from src.services.jobs import JobService
from src.services.openai import ProviderError, ProviderUnavailable
from tests.conftest import FakeAIService
from tests.test_detect import PLAIN_ZIP

GUIDE = b"# Guide\n\nSome text."
OTHER_KEY = "second-api-key"


def upload(client, content=GUIDE, filename="guide.md", **kwargs):
    return client.post("/documents", files={"file": (filename, content)}, **kwargs)


def start_job(client, document_id, steps=(), exports=("vitepress",), **kwargs):
    pipeline = {"steps": list(steps), "exports": list(exports)}
    return client.post(
        "/jobs", json={"document_id": document_id, "pipeline": pipeline}, **kwargs
    )


def finished(client, job_id):
    """The job once it has succeeded or failed, polled as a client would."""
    deadline = time.monotonic() + 5
    while (job := client.get(f"/jobs/{job_id}").json())["status"] in (
        "queued",
        "running",
    ):
        assert time.monotonic() < deadline, f"job {job_id} still {job['status']}"
        time.sleep(0.01)
    return job


def test_an_upload_is_stored_with_its_type_size_and_hash(jobs_client):
    response = upload(jobs_client)

    assert response.status_code == 201
    body = response.json()
    assert body["document_id"]
    assert (body["filename"], body["mime"], body["size"]) == (
        "guide.md",
        "text/markdown",
        len(GUIDE),
    )
    assert body["sha256"] == hashlib.sha256(GUIDE).hexdigest()


@pytest.mark.parametrize(
    ("content", "filename", "code"),
    [
        (PLAIN_ZIP, "archive.zip", "unsupported_type"),
        (PLAIN_ZIP, "notes.md", "type_mismatch"),
    ],
)
def test_an_upload_no_extractor_reads_is_refused(jobs_client, content, filename, code):
    response = upload(jobs_client, content, filename)

    assert response.status_code == 415
    assert response.json()["code"] == code


def test_a_job_exports_every_textual_format(jobs_client):
    document_id = upload(jobs_client).json()["document_id"]
    exports = ["markdown", "text", "json", "jsonl"]

    started = start_job(
        jobs_client, document_id, steps=[{"processor": "chunk"}], exports=exports
    )

    job_id = started.json()["job_id"]
    job = finished(jobs_client, job_id)
    assert job["status"] == "succeeded"
    assert {output["format"]: output["media_type"] for output in job["outputs"]} == {
        "markdown": "text/markdown; charset=utf-8",
        "text": "text/plain; charset=utf-8",
        "json": "application/json",
        "jsonl": "application/x-ndjson",
    }
    lines = jobs_client.get(f"/jobs/{job_id}/outputs/jsonl").text.splitlines()
    assert [json.loads(line)["text"] for line in lines] == [GUIDE.decode()]
    text = jobs_client.get(f"/jobs/{job_id}/outputs/text")
    assert text.text == "Guide\n\nSome text.\n"
    assert text.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''guide.txt"
    )


def test_a_pdf_upload_becomes_markdown_through_a_job(jobs_client):
    from tests.test_pdf_extractor import report

    upload = jobs_client.post(
        "/documents", files={"file": ("report.pdf", report(), "application/pdf")}
    )
    assert upload.json()["mime"] == "application/pdf"

    started = start_job(jobs_client, upload.json()["document_id"], steps=[])

    job_id = started.json()["job_id"]
    assert finished(jobs_client, job_id)["status"] == "succeeded"
    markdown = jobs_client.get(f"/jobs/{job_id}/outputs/vitepress").text
    assert markdown.startswith("# Annual report\n\nSales grew")
    assert "| North | 120 |" in markdown


def test_a_job_without_steps_exports_the_document(jobs_client, ai):
    document_id = upload(jobs_client).json()["document_id"]

    started = start_job(jobs_client, document_id)

    assert started.status_code == 202
    job_id = started.json()["job_id"]
    assert started.headers["location"] == f"/jobs/{job_id}"
    job = finished(jobs_client, job_id)
    assert job["status"] == "succeeded"
    assert job["error"] is None
    [output] = job["outputs"]
    assert output["format"] == "vitepress"
    exported = jobs_client.get(output["url"])
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "text/markdown; charset=utf-8"
    assert exported.text == GUIDE.decode()
    assert ai.prompts == []


def test_a_job_runs_its_steps_with_the_llm_and_reports_their_usage(jobs_client, ai):
    document_id = upload(jobs_client).json()["document_id"]

    job_id = start_job(
        jobs_client,
        document_id,
        steps=[{"processor": "enhance", "params": {"language": "en"}}],
    ).json()["job_id"]

    job = finished(jobs_client, job_id)
    assert job["status"] == "succeeded"
    assert job["usage"] == {
        "prompt_tokens": 3,
        "completion_tokens": 2,
        "total_tokens": 5,
    }
    # The fake LLM answers each chunk in capitals.
    output = jobs_client.get(f"/jobs/{job_id}/outputs/vitepress")
    assert output.text == GUIDE.decode().upper()


def test_another_keys_document_and_job_are_not_found(jobs_client):
    other = {"X-API-Key": OTHER_KEY}
    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]

    assert start_job(jobs_client, document_id, headers=other).status_code == 404
    assert jobs_client.get(f"/jobs/{job_id}", headers=other).status_code == 404
    assert (
        jobs_client.get(f"/jobs/{job_id}/outputs/vitepress", headers=other).status_code
        == 404
    )


def test_a_job_on_an_unknown_document_is_not_found(jobs_client):
    response = start_job(jobs_client, "no-such-document")

    assert response.status_code == 404
    assert response.json()["code"] == "document_not_found"


def test_an_unknown_job_is_not_found(jobs_client):
    response = jobs_client.get("/jobs/no-such-job")

    assert response.status_code == 404
    assert response.json()["code"] == "job_not_found"


@pytest.mark.parametrize(
    ("steps", "exports", "code"),
    [
        ([{"processor": "summarise"}], ["vitepress"], "unknown_plugin"),
        ([], ["docx-but-not-registered"], "unknown_plugin"),
        (
            [{"processor": "translate", "params": {"source_language": "en"}}],
            ["vitepress"],
            "invalid_params",
        ),
        # A job may only pick the models a translation request may pick.
        (
            [
                {
                    "processor": "translate",
                    "params": {
                        "source_language": "en",
                        "target_language": "fr",
                        "model_name": "expensive-model",
                    },
                }
            ],
            ["vitepress"],
            "invalid_params",
        ),
    ],
)
def test_a_pipeline_the_registry_refuses_starts_no_job(
    jobs_client, ai, steps, exports, code
):
    document_id = upload(jobs_client).json()["document_id"]

    response = start_job(jobs_client, document_id, steps=steps, exports=exports)

    assert response.status_code == 422
    assert response.json()["code"] == code
    assert "location" not in response.headers
    assert ai.prompts == []


TRANSLATE_STEP = {
    "processor": "translate",
    "params": {"source_language": "en", "target_language": "fr"},
}


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ProviderError, "provider_error"),
        (ProviderUnavailable, "provider_unavailable"),
    ],
)
def test_a_failing_step_fails_the_job_with_its_code(jobs_client, ai, error, code):
    ai.error = error("upstream says: quota of account 1234 exhausted")
    document_id = upload(jobs_client, b"# FAIL\n\nThis chunk fails.").json()[
        "document_id"
    ]

    job_id = start_job(jobs_client, document_id, steps=[TRANSLATE_STEP]).json()[
        "job_id"
    ]

    job = finished(jobs_client, job_id)
    assert job["status"] == "failed"
    assert job["error"]["code"] == code
    assert job["outputs"] == []
    assert job["finished_at"] is not None
    assert "upstream" not in jobs_client.get(f"/jobs/{job_id}").text


def test_a_document_over_the_size_limit_fails_its_job(jobs_client, ai, monkeypatch):
    from src.core.config import settings

    document_id = upload(jobs_client).json()["document_id"]
    monkeypatch.setattr(settings, "max_content_chars", 5)

    job_id = start_job(jobs_client, document_id, steps=[TRANSLATE_STEP]).json()[
        "job_id"
    ]

    job = finished(jobs_client, job_id)
    assert job["status"] == "failed"
    assert job["error"]["code"] == "document_too_large"
    assert ai.prompts == []


def test_an_output_the_job_did_not_export_is_not_found(jobs_client):
    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]
    assert finished(jobs_client, job_id)["status"] == "succeeded"

    response = jobs_client.get(f"/jobs/{job_id}/outputs/json")

    assert response.status_code == 404
    assert response.json()["code"] == "output_not_found"


def test_an_output_is_served_as_a_download_named_after_the_upload(jobs_client):
    document_id = upload(jobs_client, filename="Guide d'été.md").json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]
    assert finished(jobs_client, job_id)["status"] == "succeeded"

    response = jobs_client.get(f"/jobs/{job_id}/outputs/vitepress")

    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''Guide%20d%27%C3%A9t%C3%A9.md"
    )
    assert response.headers["x-content-type-options"] == "nosniff"


def test_a_job_not_run_yet_is_queued_with_no_output(jobs_client, monkeypatch):
    async def held_back(self, job_id, llm):
        """The job waits for a free slot: nothing runs it yet."""

    monkeypatch.setattr(JobService, "run", held_back)
    document_id = upload(jobs_client).json()["document_id"]

    started = start_job(jobs_client, document_id)

    job_id = started.json()["job_id"]
    assert started.json()["status"] == "queued"
    assert jobs_client.get(f"/jobs/{job_id}").json()["status"] == "queued"
    output = jobs_client.get(f"/jobs/{job_id}/outputs/vitepress")
    assert output.status_code == 409
    assert output.json()["code"] == "job_not_finished"


def test_polling_a_job_spends_no_rate_limit(jobs_client, monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]

    statuses = {jobs_client.get(f"/jobs/{job_id}").status_code for _ in range(5)}

    assert statuses == {200}
    assert upload(jobs_client).status_code == 429


# The service on plugins the registry does not ship: failures of their own,
# and an export streamed in pieces.


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Crashing:
    name = "crashing"
    params_model = NoParams

    async def run(self, doc, params, ctx):
        raise RuntimeError("internal state: /srv/secret-path")


class StreamingExporter:
    format = "streamed"
    media_type = "text/plain; charset=utf-8"

    def export(self, artifact):
        async def pieces():
            yield b"one, "
            yield b"two"

        return pieces()


class BrokenExporter:
    format = "broken"
    media_type = "text/plain; charset=utf-8"

    def export(self, artifact):
        raise ValueError("cannot write")


class Unreadable:
    """An extractor that cannot read the Markdown it claims."""

    name = "unreadable"
    mime_types = frozenset({"text/markdown"})

    async def extract(self, data, options):
        raise ExtractionError("damaged file")


class Overlaps:
    """A processor that records how many of its runs overlap."""

    name = "overlaps"
    params_model = NoParams

    def __init__(self):
        self.running = 0
        self.most = 0

    async def run(self, doc, params, ctx):
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.05)
        self.running -= 1
        return Artifact(document=doc)


def registry_of(extractors=None, processors=()):
    return Registry(
        extractors=extractors or [MarkdownExtractor()],
        processors=[Crashing(), *processors],
        exporters=[StreamingExporter(), BrokenExporter()],
    )


async def open_service(data_dir, registry, concurrency=2):
    store = JobStore(f"sqlite+aiosqlite:///{data_dir / 'jobs.db'}")
    await store.create_schema()
    return JobService(store, FileStore(data_dir / "files"), registry, concurrency)


async def count_rows(store, table):
    async with store.engine.connect() as connection:
        result = await connection.execute(select(func.count()).select_from(table))
        return result.scalar_one()


def run_job(data_dir, steps, exports, extractors=None):
    """Upload the guide, run one job to its end: the job and its outputs."""

    async def scenario():
        service = await open_service(data_dir, registry_of(extractors))
        try:
            document = await service.add_document("owner", "guide.md", GUIDE)
            spec = PipelineSpec(steps=steps, exports=exports)
            job = await service.submit("owner", document.id, spec)
            await service.run(job.id, FakeAIService())
            job = await service.job("owner", job.id)
            outputs = {
                output["format"]: (
                    await service.output("owner", job.id, output["format"])
                ).data
                for output in job.outputs
            }
            return job, outputs
        finally:
            await service.close()

    return asyncio.run(scenario())


def test_an_unexpected_error_fails_the_job_without_its_text(tmp_path):
    job, outputs = run_job(tmp_path, [Step(processor="crashing")], ["streamed"])

    assert (job.status, job.error_code, job.error_detail) == (
        "failed",
        "job_failed",
        "The job failed",
    )
    assert outputs == {}


def test_a_failing_export_fails_the_job(tmp_path):
    job, _ = run_job(tmp_path, [], ["broken"])

    assert (job.status, job.error_code) == ("failed", "export_failed")


def test_an_export_streamed_in_pieces_is_stored_whole(tmp_path):
    job, outputs = run_job(tmp_path, [], ["streamed"])

    assert job.status == "succeeded"
    assert outputs == {"streamed": b"one, two"}


def test_an_unreadable_document_fails_its_job_with_extraction_failed(tmp_path):
    job, outputs = run_job(tmp_path, [], ["streamed"], extractors=[Unreadable()])

    assert (job.status, job.error_code) == ("failed", "extraction_failed")
    assert outputs == {}


def test_a_refused_upload_or_pipeline_stores_nothing(tmp_path):
    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            with pytest.raises(TypeMismatch):
                await service.add_document("owner", "notes.md", PLAIN_ZIP)
            document = await service.add_document("owner", "guide.md", GUIDE)
            for step in (
                Step(processor="summarise"),
                Step(processor="crashing", params={"x": 1}),
            ):
                with pytest.raises((UnknownPlugin, ValidationError)):
                    await service.submit(
                        "owner",
                        document.id,
                        PipelineSpec(steps=[step], exports=["streamed"]),
                    )
            return (
                await count_rows(service.store, documents),
                await count_rows(service.store, jobs),
            )
        finally:
            await service.close()

    assert asyncio.run(scenario()) == (1, 0)
    assert (
        len([path for path in (tmp_path / "files").rglob("*") if path.is_file()]) == 1
    )


@pytest.mark.parametrize("concurrency", [1, 2])
def test_at_most_job_concurrency_jobs_run_at_once(tmp_path, concurrency):
    overlaps = Overlaps()

    async def scenario():
        service = await open_service(
            tmp_path, registry_of(processors=[overlaps]), concurrency
        )
        document = await service.add_document("owner", "guide.md", GUIDE)
        spec = PipelineSpec(steps=[Step(processor="overlaps")], exports=["streamed"])
        started = [await service.submit("owner", document.id, spec) for _ in range(3)]
        for job in started:
            service.start(job.id, FakeAIService())
        # Closing lets the running jobs finish first.
        await service.close()
        return [(await service.store.job(job.id)).status for job in started]

    assert asyncio.run(scenario()) == ["succeeded"] * 3
    assert overlaps.most == concurrency
