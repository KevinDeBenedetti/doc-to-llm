"""A job's progress events over Server-Sent Events (#129)."""

import asyncio
import json

import pytest

from src.domain.pipeline import PipelineSpec, Step
from src.domain.ports import Artifact
from src.services.jobs import JobEnd, ProgressEvent
from tests.test_jobs import (
    OTHER_KEY,
    TRANSLATE_STEP,
    NoParams,
    finished,
    open_service,
    registry_of,
    start_job,
    upload,
)

FORMAT_STEP = {"processor": "vitepress-format", "params": {}}


def read_events(client, job_id, **headers):
    """The stream's events as (id, event, data) tuples, read to its end."""
    with client.stream("GET", f"/jobs/{job_id}/events", headers=headers) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        text = "".join(response.iter_text())
    events = []
    for frame in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.split("\n"))
        events.append(
            (
                fields.get("id"),
                fields.get("event", "message"),
                json.loads(fields["data"]),
            )
        )
    return events


def finished_job(client, steps, content=b"# Guide\n\nSome text."):
    document_id = upload(client, content).json()["document_id"]
    job_id = start_job(client, document_id, steps=steps).json()["job_id"]
    finished(client, job_id)
    return job_id


def test_a_finished_jobs_events_come_in_order_then_its_end(jobs_client):
    job_id = finished_job(jobs_client, [FORMAT_STEP])

    events = read_events(jobs_client, job_id)

    assert [(id_, kind, data["status"]) for id_, kind, data in events] == [
        ("1", "message", "vitepress_done"),
        ("2", "message", "utilities_done"),
        (None, "end", "succeeded"),
    ]
    assert events[0][2]["progress"] == 30
    assert events[-1][2] == {"status": "succeeded", "error": None}


def test_a_reconnect_gets_only_the_later_events(jobs_client):
    job_id = finished_job(jobs_client, [FORMAT_STEP])

    events = read_events(jobs_client, job_id, **{"Last-Event-ID": "1"})

    assert [(id_, data["status"]) for id_, _, data in events] == [
        ("2", "utilities_done"),
        (None, "succeeded"),
    ]


def test_the_stream_of_a_failed_job_ends_with_its_error(jobs_client, ai):
    from src.services.openai import ProviderUnavailable

    ai.error = ProviderUnavailable("upstream detail")
    job_id = finished_job(jobs_client, [TRANSLATE_STEP], b"# FAIL\n\nThis chunk fails.")

    [(_, kind, data)] = read_events(jobs_client, job_id)

    assert kind == "end"
    assert data == {
        "status": "failed",
        "error": {"code": "provider_unavailable", "detail": "LLM provider unavailable"},
    }


@pytest.mark.parametrize(
    "last_event_id", [b"x", b"-1", b"+1", b"\xb2", b"1.5", b"9" * 30]
)
def test_a_bad_last_event_id_is_refused(jobs_client, last_event_id):
    job_id = finished_job(jobs_client, [])

    response = jobs_client.get(
        f"/jobs/{job_id}/events", headers={"Last-Event-ID": last_event_id}
    )

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_last_event_id"


def test_another_keys_job_has_no_events(jobs_client):
    job_id = finished_job(jobs_client, [])

    response = jobs_client.get(
        f"/jobs/{job_id}/events", headers={"X-API-Key": OTHER_KEY}
    )

    assert response.status_code == 404


class Gated:
    """Emits, waits for its gate to open, emits again."""

    name = "gated"
    params_model = NoParams

    def __init__(self):
        self.gate = asyncio.Event()
        # Set once the first event is stored: the job's start (a cold
        # extraction spawns a process) takes longer than a short keep-alive.
        self.first_sent = asyncio.Event()

    async def run(self, doc, params, ctx):
        await ctx.emit({"status": "first", "progress": 10, "message": "one"})
        self.first_sent.set()
        await self.gate.wait()
        await ctx.emit({"status": "second", "progress": 60, "message": "two"})
        return Artifact(document=doc)


def test_a_running_job_is_followed_until_it_ends(tmp_path):
    gated = Gated()

    async def scenario():
        service = await open_service(tmp_path, registry_of(processors=[gated]))
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(steps=[Step(processor="gated")], exports=["streamed"])
            job = await service.submit("owner", document.id, spec)
            service.start(job.id, llm=None)
            seen = []
            async for event in service.events(job.id, poll_seconds=0.01):
                seen.append(event)
                if isinstance(event, ProgressEvent) and event.data["status"] == "first":
                    gated.gate.set()
            return seen
        finally:
            gated.gate.set()  # a failure above must not leave the job waiting
            await service.close()

    seen = asyncio.run(scenario())

    assert seen == [
        ProgressEvent(1, {"status": "first", "progress": 10, "message": "one"}),
        ProgressEvent(2, {"status": "second", "progress": 60, "message": "two"}),
        JobEnd("succeeded", None),
    ]


@pytest.mark.parametrize("after", [0, 5])
def test_events_after_the_last_one_give_only_the_end(tmp_path, after):
    async def scenario():
        service = await open_service(tmp_path, registry_of())
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(steps=[], exports=["streamed"])
            job = await service.submit("owner", document.id, spec)
            await service.run(job.id, llm=None)
            return [event async for event in service.events(job.id, after=after)]
        finally:
            await service.close()

    [end] = asyncio.run(scenario())

    assert end == JobEnd("succeeded", None)


class Chatty:
    """Emits what the old streaming events carry, and an object JSON cannot hold."""

    name = "chatty"
    params_model = NoParams

    async def run(self, doc, params, ctx):
        await ctx.emit(
            {
                "status": "ai_done",
                "progress": 85,
                "message": "x" * 2000,
                "enhanced_content": "the whole document",
                "result": object(),
            }
        )
        return Artifact(document=doc)


def run_with(tmp_path, processor, **events_options):
    """Run one job of `processor`, then read its events."""

    async def scenario():
        service = await open_service(tmp_path, registry_of(processors=[processor]))
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(
                steps=[Step(processor=processor.name)], exports=["streamed"]
            )
            job = await service.submit("owner", document.id, spec)
            await service.run(job.id, llm=None)
            return [e async for e in service.events(job.id, **events_options)]
        finally:
            await service.close()

    return asyncio.run(scenario())


def test_an_event_keeps_its_status_progress_and_short_message_only(tmp_path):
    progress, end = run_with(tmp_path, Chatty())

    assert progress == ProgressEvent(
        1, {"status": "ai_done", "progress": 85, "message": "x" * 500}
    )
    assert end == JobEnd("succeeded", None)


def test_a_quiet_running_job_gets_keep_alives_then_the_stream_stops(tmp_path):
    gated = Gated()

    async def scenario():
        service = await open_service(tmp_path, registry_of(processors=[gated]))
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(steps=[Step(processor="gated")], exports=["streamed"])
            job = await service.submit("owner", document.id, spec)
            service.start(job.id, llm=None)
            await asyncio.wait_for(gated.first_sent.wait(), timeout=30)
            return [
                e
                async for e in service.events(
                    job.id, poll_seconds=0.01, keep_alive_seconds=0.03, max_seconds=0.2
                )
            ]
        finally:
            gated.gate.set()
            await service.close()

    seen = asyncio.run(scenario())

    assert seen[0] == ProgressEvent(
        1, {"status": "first", "progress": 10, "message": "one"}
    )
    assert None in seen[1:]  # keep-alives while nothing happens
    assert not any(isinstance(e, JobEnd) for e in seen)  # cut before the end


def test_the_events_of_a_deleted_job_go_with_it(tmp_path):
    from sqlalchemy import delete, func, select, text

    from src.services.job_store import job_events, jobs

    async def scenario():
        service = await open_service(tmp_path, registry_of(processors=[Chatty()]))
        try:
            document = await service.add_document("owner", "guide.md", b"# Guide")
            spec = PipelineSpec(steps=[Step(processor="chatty")], exports=["streamed"])
            job = await service.submit("owner", document.id, spec)
            await service.run(job.id, llm=None)
            async with service.store.engine.begin() as connection:
                await connection.execute(text("PRAGMA foreign_keys=ON"))
                await connection.execute(delete(jobs).where(jobs.c.id == job.id))
                result = await connection.execute(
                    select(func.count()).select_from(job_events)
                )
                return result.scalar_one()
        finally:
            await service.close()

    assert asyncio.run(scenario()) == 0
