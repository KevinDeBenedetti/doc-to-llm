"""Jobs whose run stopped, and retries of an unavailable provider (#130)."""

import asyncio
from datetime import timedelta

from src.domain.pipeline import PipelineSpec, Step
from src.domain.ports import Artifact
from src.services.job_store import utc_now
from src.services.openai import ProviderError, ProviderUnavailable
from tests.test_jobs import (
    NoParams,
    finished,
    open_service,
    registry_of,
    start_job,
    upload,
)


class Flaky:
    """Raises the errors it was given, one per run, then succeeds."""

    name = "flaky"
    params_model = NoParams

    def __init__(self, *errors):
        self.errors = list(errors)
        self.runs = 0

    async def run(self, doc, params, ctx):
        self.runs += 1
        await ctx.emit({"status": f"run {self.runs}", "progress": 10, "message": ""})
        if self.errors:
            raise self.errors.pop(0)
        return Artifact(document=doc)


async def service_with(tmp_path, processor, **options):
    service = await open_service(tmp_path, registry_of(processors=[processor]))
    service.max_attempts = options.get("max_attempts", 2)
    service.retry_seconds = options.get("retry_seconds", 0.01)
    service.lease_seconds = options.get("lease_seconds", 60)
    return service


async def submitted(service, processor_name="flaky"):
    document = await service.add_document("owner", "guide.md", b"# Guide")
    spec = PipelineSpec(steps=[Step(processor=processor_name)], exports=["streamed"])
    return await service.submit("owner", document.id, spec)


async def until_finished(service, job_id):
    for _ in range(500):
        job = await service.store.job(job_id)
        if job.status in ("succeeded", "failed"):
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} is still {job.status}")


def left_running(attempts, lease_left):
    """The columns of a job a stopped process was running."""
    return {
        "status": "running",
        "attempts": attempts,
        "lease_until": utc_now() + timedelta(seconds=lease_left),
    }


def test_a_job_left_running_runs_again_at_startup(tmp_path):
    flaky = Flaky()

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            await service.store.update_job(job.id, **left_running(1, -1))
            await service.recover(llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert job.status == "succeeded"
    assert job.attempts == 2
    assert flaky.runs == 1


def test_a_job_left_running_past_its_attempts_fails_as_worker_stopped(tmp_path):
    flaky = Flaky()

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            await service.store.update_job(job.id, **left_running(2, -1))
            await service.recover(llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.error_code, job.attempts) == ("failed", "worker_stopped", 2)
    assert job.finished_at is not None
    assert flaky.runs == 0


def test_a_job_another_live_process_runs_is_left_alone(tmp_path):
    flaky = Flaky()

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            await service.store.update_job(job.id, **left_running(1, 30))
            await service.recover(llm=None)
            await asyncio.sleep(0.05)
            return await service.store.job(job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.attempts, flaky.runs) == ("running", 1, 0)


def test_a_job_left_running_on_a_live_lease_is_taken_up_once_it_expires(tmp_path):
    flaky = Flaky()

    async def scenario():
        service = await service_with(tmp_path, flaky, lease_seconds=0.05)
        try:
            job = await submitted(service)
            # The process running it stopped a moment ago: its lease still runs.
            await service.store.update_job(job.id, **left_running(1, 0.1))
            service.watch(llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.attempts, flaky.runs) == ("succeeded", 2, 1)


def test_a_job_left_queued_runs_at_startup(tmp_path):
    flaky = Flaky()

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            await service.recover(llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.attempts, flaky.runs) == ("succeeded", 1, 1)


def test_a_job_is_claimed_by_one_process_only(tmp_path):
    async def scenario():
        service = await service_with(tmp_path, Flaky())
        try:
            job = await submitted(service)
            now = utc_now()
            lease = now + timedelta(seconds=60)
            return [await service.store.claim(job.id, lease, now) for _ in range(2)]
        finally:
            await service.close()

    assert asyncio.run(scenario()) == [True, False]


def test_an_unavailable_provider_is_retried_then_the_job_succeeds(tmp_path):
    flaky = Flaky(ProviderUnavailable("down"))

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            service.start(job.id, llm=None)
            done = await until_finished(service, job.id)
            events = [e async for e in service.events(job.id)]
            return done, events
        finally:
            await service.close()

    job, events = asyncio.run(scenario())

    assert (job.status, job.attempts, flaky.runs) == ("succeeded", 2, 2)
    # The second attempt's events follow the first's.
    assert [(e.seq, e.data["status"]) for e in events[:-1]] == [
        (1, "run 1"),
        (2, "run 2"),
    ]


def test_an_unavailable_provider_fails_the_job_past_its_attempts(tmp_path):
    flaky = Flaky(*[ProviderUnavailable("down")] * 3)

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            service.start(job.id, llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.error_code, job.attempts) == (
        "failed",
        "provider_unavailable",
        2,
    )
    assert flaky.runs == 2


def test_a_wrong_provider_key_fails_at_once(tmp_path):
    flaky = Flaky(ProviderError("401 invalid key"))

    async def scenario():
        service = await service_with(tmp_path, flaky)
        try:
            job = await submitted(service)
            service.start(job.id, llm=None)
            return await until_finished(service, job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert (job.status, job.error_code, job.attempts) == ("failed", "provider_error", 1)
    assert flaky.runs == 1


class Slow:
    name = "slow"
    params_model = NoParams

    async def run(self, doc, params, ctx):
        await asyncio.sleep(0.3)
        return Artifact(document=doc)


def test_a_running_job_keeps_its_lease(tmp_path):
    async def scenario():
        service = await service_with(tmp_path, Slow(), lease_seconds=0.09)
        try:
            job = await submitted(service, "slow")
            service.start(job.id, llm=None)
            await asyncio.sleep(0.2)
            running, checked_at = await service.store.job(job.id), utc_now()
            await until_finished(service, job.id)
            return running, checked_at
        finally:
            await service.close()

    running, checked_at = asyncio.run(scenario())

    # Claimed for 0.09 s, 0.2 s ago: renewed since.
    assert running.status == "running"
    assert running.lease_until > checked_at


class SlowThenDown:
    """Fails as an unavailable provider once the service started closing."""

    name = "slow-down"
    params_model = NoParams

    async def run(self, doc, params, ctx):
        await asyncio.sleep(0.2)
        raise ProviderUnavailable("down")


def test_closing_keeps_a_job_whose_attempt_fails_queued_for_the_next_start(tmp_path):
    async def scenario():
        service = await service_with(tmp_path, SlowThenDown(), retry_seconds=5)
        job = await submitted(service, "slow-down")
        service.start(job.id, llm=None)
        await asyncio.sleep(0.05)
        loop = asyncio.get_running_loop()
        began = loop.time()
        store = service.store
        await service.close()
        took = loop.time() - began
        # close() disposed of the engine; a new connection opens on demand.
        return took, await store.job(job.id)

    took, job = asyncio.run(scenario())

    assert took < 2  # not the 5 s wait of the retry
    assert (job.status, job.attempts) == ("queued", 1)


class Counted:
    """Records whether its run got to its end."""

    name = "counted"
    params_model = NoParams

    def __init__(self):
        self.ended = False

    async def run(self, doc, params, ctx):
        await asyncio.sleep(0.4)
        self.ended = True
        return Artifact(document=doc)


def test_a_run_that_lost_its_lease_stops_and_records_nothing(tmp_path):
    counted = Counted()

    async def scenario():
        service = await service_with(tmp_path, counted, lease_seconds=0.06)
        try:
            job = await submitted(service, "counted")
            service.start(job.id, llm=None)
            await asyncio.sleep(0.05)
            # Another process took the job over: the attempt is no longer this one's.
            await service.store.update_job(job.id, attempts=5)
            await asyncio.sleep(0.5)
            return await service.store.job(job.id)
        finally:
            await service.close()

    job = asyncio.run(scenario())

    assert counted.ended is False
    assert (job.status, job.attempts, job.outputs) == ("running", 5, [])


def test_a_jobs_status_shows_its_attempts(jobs_client):
    document_id = upload(jobs_client).json()["document_id"]
    job_id = start_job(jobs_client, document_id).json()["job_id"]

    assert finished(jobs_client, job_id)["attempts"] == 1


def test_the_app_takes_up_a_job_left_running_when_it_starts(ai, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import main
    from src.core.config import settings
    from src.core.security import key_digest
    from src.services.jobs import JobService
    from tests.conftest import API_KEY

    async def seed():
        service = await JobService.open(tmp_path, 1)
        try:
            owner = key_digest(API_KEY)
            document = await service.add_document(owner, "guide.md", b"# Guide")
            spec = PipelineSpec(steps=[], exports=["markdown"])
            job = await service.submit(owner, document.id, spec)
            await service.store.update_job(job.id, **left_running(1, -1))
            return job.id
        finally:
            await service.close()

    job_id = asyncio.run(seed())
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))

    with TestClient(main.app, headers={"X-API-Key": API_KEY}) as client:
        job = finished(client, job_id)

    assert (job["status"], job["attempts"]) == ("succeeded", 2)
