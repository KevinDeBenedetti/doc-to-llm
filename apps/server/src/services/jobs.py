"""Uploaded documents and the jobs that run pipelines on them (#86).

The "simple mode" of #86: a job runs in the API process, after the request
that created it, at most JOB_CONCURRENCY at once. It extracts the document,
runs the pipeline's steps, then writes each export. Rows live in a SQL
database (`JobStore`), bytes in a `FileStore`. An owner is an opaque string,
the digest of the caller's API key.
"""

import asyncio
import hashlib
import logging
import mimetypes
import time
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.core.config import settings
from src.core.plugins import PLUGINS, Registry
from src.core.telemetry import job_span, record_job
from src.domain.pipeline import PipelineSpec, run_steps
from src.domain.ports import ChatModel, Emit, Event, ExtractionError, RunContext
from src.extractors.detect import UnsupportedType
from src.services.extraction import extract_file, extractor_of
from src.services.files import FileStore
from src.services.job_store import (
    DocumentRecord,
    JobRecord,
    JobState,
    JobStore,
    utc_now,
)
from src.services.openai import ProviderError, ProviderUnavailable
from src.services.structured import InvalidReply
from src.services.usage import TokenUsage

logger = logging.getLogger(__name__)

# A retry's first wait, and how long a claim on a job lasts (#130).
RETRY_SECONDS = 5.0
LEASE_SECONDS = 60.0
# How often the purge of old documents and jobs runs (#132).
PURGE_SECONDS = 3600.0
# Rows one statement of the purge deletes at most.
PURGE_BATCH = 500


class DocumentNotFound(LookupError):
    """No document of that id belongs to the caller."""


class JobNotFound(LookupError):
    """No job of that id belongs to the caller."""


class JobNotFinished(Exception):
    """The job is queued or running: its outputs are not written yet."""


class OutputNotFound(LookupError):
    """The job wrote no export in that format."""


class JobFailed(Exception):
    """A job cannot finish: a stable `code` and an English `detail`."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def failure_of(error: Exception) -> JobFailed:
    """The code and message a caller sees for a job's error, never a provider's text."""
    match error:
        case JobFailed():
            return error
        case ProviderUnavailable():
            return JobFailed("provider_unavailable", "LLM provider unavailable")
        case ProviderError():
            return JobFailed("provider_error", "LLM provider error")
        case InvalidReply():
            return JobFailed(
                "invalid_llm_reply",
                "The LLM replied twice without the expected JSON",
            )
        case ExtractionError() | UnsupportedType():
            return JobFailed("extraction_failed", str(error))
        case _:
            return JobFailed("job_failed", "The job failed")


# What a job's stored event keeps of what its step emitted: no content, no
# object JSON cannot hold, a bounded message.
EVENT_FIELDS = ("status", "progress", "message")
MAX_EVENT_MESSAGE = 500


def stored_event(event: Event) -> dict[str, Any]:
    """The part of a step's event a job stores and streams."""
    kept: dict[str, Any] = {}
    for key in EVENT_FIELDS:
        value = event.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            kept[key] = value
        elif value is not None:
            kept[key] = str(value)[:MAX_EVENT_MESSAGE]
    return kept


@dataclass(frozen=True)
class ProgressEvent:
    """A progress event a job's step emitted, numbered from 1 (`seq`)."""

    seq: int
    data: dict[str, Any]


@dataclass(frozen=True)
class JobEnd:
    """The end of a job's events: its final status and error, if any."""

    status: JobState
    error: dict[str, str] | None


def job_end(job: JobRecord) -> JobEnd:
    error = (
        {"code": job.error_code, "detail": job.error_detail or ""}
        if job.error_code
        else None
    )
    return JobEnd(job.status, error)


@dataclass(frozen=True)
class Output:
    data: bytes
    media_type: str
    filename: str


def _document_key(document_id: str) -> str:
    return f"documents/{document_id}"


def _outputs_key(job_id: str) -> str:
    """Every export of a job, all its attempts."""
    return f"outputs/{job_id}"


def _output_key(job_id: str, attempt: int, export_format: str) -> str:
    """An attempt's export: a run that lost its lease overwrites no other's."""
    return f"{_outputs_key(job_id)}/{attempt}/{export_format}"


def _output_filename(source: str, export_format: str, media_type: str) -> str:
    """`guide.md` exported as Markdown stays `guide.md`; `.<format>` when unknown."""
    extension = mimetypes.guess_extension(media_type.split(";")[0].strip())
    return f"{Path(source).stem}{extension or f'.{export_format}'}"


async def _collect(output: bytes | AsyncIterator[bytes]) -> bytes:
    if isinstance(output, bytes):
        return output
    return b"".join([chunk async for chunk in output])


def _log_crash(task: "asyncio.Task[None]") -> None:
    """Log a job task that stopped on an error before recording how it ended."""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error(
            "%s stopped before recording its end", task.get_name(), exc_info=error
        )


class JobService:
    def __init__(
        self,
        store: JobStore,
        files: FileStore,
        registry: Registry = PLUGINS,
        concurrency: int = 2,
        max_attempts: int = 2,
    ) -> None:
        self.store = store
        self.files = files
        self.registry = registry
        # Runs a job may be claimed for: each claim counts one (#130).
        self.max_attempts = max_attempts
        # The wait before a retry, doubled at each attempt.
        self.retry_seconds = RETRY_SECONDS
        # How long a claim holds a job; renewed at a third of it while it runs.
        self.lease_seconds = LEASE_SECONDS
        self._slots = asyncio.Semaphore(max(1, concurrency))
        # The jobs this process runs or will: a task lives only while referenced.
        self._running: set[asyncio.Task[None]] = set()
        # Those still waiting to start, which closing the service cancels.
        self._waiting: set[asyncio.Task[None]] = set()
        # The jobs those tasks are for, so a rescan starts none twice.
        self._scheduled: set[str] = set()
        self._watcher: asyncio.Task[None] | None = None
        self._closing = False
        self._purger: asyncio.Task[None] | None = None

    @classmethod
    async def open(
        cls, data_dir: Path, concurrency: int, max_attempts: int = 2
    ) -> "JobService":
        """The service on `data_dir`: its SQLite database and its files.

        A directory it creates is readable by the process's user only.
        """
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        store = JobStore(f"sqlite+aiosqlite:///{data_dir / 'doc-to-llm.db'}")
        await store.create_schema()
        return cls(
            store,
            FileStore(data_dir / "files"),
            concurrency=concurrency,
            max_attempts=max_attempts,
        )

    async def close(self) -> None:
        """Let the running jobs finish, then close the store.

        A job waiting for its retry stays queued, for the next start.
        """
        self._closing = True
        background = [t for t in (self._watcher, self._purger) if t is not None]
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        for task in self._waiting:
            task.cancel()
        while self._running:
            await asyncio.gather(*self._running, return_exceptions=True)
        await self.store.close()

    def start(self, job_id: str, llm: ChatModel, delay: float = 0) -> None:
        """Run a queued job in this process after `delay` seconds, in the background.

        A closing service starts none: the job stays queued for the next start.
        """
        if self._closing:
            return
        task = asyncio.create_task(
            self._run_after(job_id, llm, delay), name=f"job {job_id}"
        )
        self._running.add(task)
        self._scheduled.add(job_id)
        if delay > 0:
            self._waiting.add(task)
            task.add_done_callback(self._waiting.discard)
        task.add_done_callback(self._running.discard)
        task.add_done_callback(lambda _: self._scheduled.discard(job_id))
        task.add_done_callback(_log_crash)

    def watch(self, llm: ChatModel) -> None:
        """Take up stopped jobs every lease period, until the service closes.

        A process that stopped a moment ago left its jobs on a lease still
        running at the next start, and a worker can stop while another runs
        on: the jobs are taken up once their lease expires.
        """

        async def rescan() -> None:
            while True:
                await asyncio.sleep(self.lease_seconds)
                try:
                    await self.recover(llm)
                except Exception:
                    logger.exception("Looking for stopped jobs failed")

        self._watcher = asyncio.create_task(rescan(), name="stopped jobs")

    async def _run_after(self, job_id: str, llm: ChatModel, delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
            task = asyncio.current_task()
            if task is not None:
                self._waiting.discard(task)
        await self.run(job_id, llm)

    async def purge(
        self, now: datetime | None = None, batch: int = PURGE_BATCH
    ) -> dict[str, int]:
        """Delete what is older than RETENTION_DAYS, `batch` rows at a time.

        A job that finished before the cutoff goes with its events and
        outputs; then a document uploaded before it that no job uses. An
        unfinished job, and its document, stay. Rows go first, then their
        files: a purge cut short leaves files no row points to, never a row
        whose file is gone. Counts the rows this purge deleted.
        """
        cutoff = (now or utc_now()) - timedelta(days=settings.retention_days)
        purged = {"jobs": 0, "documents": 0}
        while job_ids := await self.store.delete_expired_jobs(cutoff, batch):
            purged["jobs"] += len(job_ids)
            for job_id in job_ids:
                await self._delete_file(_outputs_key(job_id))
        while document_ids := await self.store.delete_expired_documents(cutoff, batch):
            purged["documents"] += len(document_ids)
            for document_id in document_ids:
                await self._delete_file(_document_key(document_id))
        if purged["jobs"] or purged["documents"]:
            logger.info(
                "Purged %d jobs and %d documents past %d days",
                purged["jobs"],
                purged["documents"],
                settings.retention_days,
            )
        return purged

    async def _delete_file(self, key: str) -> None:
        """Delete a purged row's file; a failure is logged, the purge goes on."""
        try:
            await self.files.delete(key)
        except OSError:
            logger.exception("Deleting %s failed: it stays on disk", key)

    def keep_purging(self, every_seconds: float = PURGE_SECONDS) -> None:
        """Purge now, then every `every_seconds`, until the service closes."""

        async def purge_forever() -> None:
            while True:
                try:
                    await self.purge()
                except Exception:
                    logger.exception("Purging old documents and jobs failed")
                await asyncio.sleep(every_seconds)

        if self._purger is not None:
            self._purger.cancel()
        self._purger = asyncio.create_task(purge_forever(), name="purge")

    async def recover(self, llm: ChatModel) -> None:
        """Take up the jobs a stopped process left, at startup.

        One left running on an expired lease runs again while under its
        attempts, and fails with `worker_stopped` past them; one left queued
        runs when due. A job another live process holds is left alone.
        """
        now = utc_now()
        for job in await self.store.stopped_jobs(now):
            if job.id in self._scheduled:
                continue  # this process runs it, or will
            if job.status == "running" and job.attempts >= self.max_attempts:
                if await self.store.fail_stopped(
                    job.id,
                    now,
                    error_code="worker_stopped",
                    error_detail="The job stopped with the process running it",
                ):
                    logger.warning("Job %s failed: worker_stopped", job.id)
                continue
            due = job.lease_until if job.status == "queued" else None
            delay = (due - now).total_seconds() if due is not None else 0
            self.start(job.id, llm, max(delay, 0))

    async def add_document(
        self, owner: str, filename: str, data: bytes
    ) -> DocumentRecord:
        """Store an upload of a type an extractor reads.

        Raises TypeMismatch or UnsupportedType before anything is stored.
        """
        mime, _ = extractor_of(data, filename, self.registry)
        record = DocumentRecord(
            id=uuid4().hex,
            owner=owner,
            filename=filename,
            mime=mime,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            created_at=utc_now(),
        )
        await self.files.put(_document_key(record.id), data)
        await self.store.add_document(record)
        return record

    async def submit(
        self, owner: str, document_id: str, spec: PipelineSpec
    ) -> JobRecord:
        """A queued job of `spec` on the owner's document.

        Raises DocumentNotFound, and before storing anything, UnknownPlugin or
        pydantic's ValidationError for a spec the registry refuses.
        """
        if await self.store.owned_document(owner, document_id) is None:
            raise DocumentNotFound(document_id)
        self.registry.resolve(spec)
        record = JobRecord(
            id=uuid4().hex,
            owner=owner,
            document_id=document_id,
            status="queued",
            pipeline=spec.model_dump(mode="json"),
            created_at=utc_now(),
        )
        await self.store.add_job(record)
        return record

    async def job(self, owner: str, job_id: str) -> JobRecord:
        record = await self.store.owned_job(owner, job_id)
        if record is None:
            raise JobNotFound(job_id)
        return record

    async def output(self, owner: str, job_id: str, export_format: str) -> Output:
        """An export the owner's job wrote.

        Raises JobNotFound, JobNotFinished while the job is queued or running,
        and OutputNotFound for a format it did not write (none when it failed).
        """
        job = await self.job(owner, job_id)
        if job.status in ("queued", "running"):
            raise JobNotFinished(job_id)
        written = next((o for o in job.outputs if o["format"] == export_format), None)
        document = await self.store.document(job.document_id)
        if written is None or document is None:
            raise OutputNotFound(export_format)
        return Output(
            data=await self._output_bytes(job_id, job.attempts, export_format),
            media_type=written["media_type"],
            filename=_output_filename(
                document.filename, export_format, written["media_type"]
            ),
        )

    async def events(
        self,
        job_id: str,
        after: int = 0,
        poll_seconds: float = 0.25,
        keep_alive_seconds: float = 15,
        max_seconds: float = 1800,
    ) -> AsyncIterator[ProgressEvent | JobEnd | None]:
        """A job's progress events past `after`, then new ones until its end.

        The store is read again every `poll_seconds` while the job runs, so a
        job run by another process is followed too. None comes after
        `keep_alive_seconds` with nothing new, for the caller to keep its
        connection alive. Past `max_seconds` the events stop without the end:
        the caller resumes after the last event it got. The caller checks the
        job is the owner's first (`job`).
        """
        loop = asyncio.get_running_loop()
        started = quiet_since = loop.time()
        while True:
            # The status first: the events a finished job stored are all in.
            job = await self.store.job(job_id)
            for seq, event in await self.store.events(job_id, after):
                after = seq
                quiet_since = loop.time()
                yield ProgressEvent(seq, event)
            if job is None or job.status not in ("queued", "running"):
                if job is not None:
                    yield job_end(job)
                return
            now = loop.time()
            if now - started >= max_seconds:
                return
            if now - quiet_since >= keep_alive_seconds:
                quiet_since = now
                yield None
            await asyncio.sleep(poll_seconds)

    async def _emitter(self, job_id: str) -> Emit:
        """The sink a job's steps send their events to: stored in order, numbered.

        One at a time, so the numbers are committed in order and a reader
        that saw event n has seen every event before it.
        """
        count = await self.store.last_event(job_id)
        lock = asyncio.Lock()

        async def emit(event: Event) -> None:
            nonlocal count
            async with lock:
                count += 1
                await self.store.add_event(job_id, count, stored_event(event))

        return emit

    async def _output_bytes(
        self, job_id: str, attempt: int, export_format: str
    ) -> bytes:
        """An export's bytes; OutputNotFound when a purge deleted them meanwhile."""
        try:
            return await self.files.get(_output_key(job_id, attempt, export_format))
        except FileNotFoundError:
            raise OutputNotFound(export_format) from None

    async def run(self, job_id: str, llm: ChatModel) -> None:
        """Run a job this process claims to its end, recording how it ended.

        An unavailable provider puts it back in the queue for a later
        attempt while it has attempts left; any other failure is final.
        """
        async with self._slots:
            now = utc_now()
            lease = timedelta(seconds=self.lease_seconds)
            if not await self.store.claim(job_id, now + lease, now):
                return  # not due, ended, or another process runs it
            job = await self.store.job(job_id)
            if job is None:
                return
            attempt = job.attempts
            pipeline = ",".join(
                step["processor"] for step in job.pipeline.get("steps", [])
            )
            current = asyncio.current_task()
            keeper = asyncio.create_task(self._keep_lease(job_id, attempt, current))
            started = time.monotonic()
            try:
                with job_span(job_id, job.owner):
                    result = await self._run_pipeline(job, llm)
            except asyncio.CancelledError:
                if not keeper.done():
                    raise  # cancelled from outside, not for a lost lease
                logger.warning("Job %s attempt %d lost its lease", job_id, attempt)
                record_job(time.monotonic() - started, "lost", pipeline)
                return
            except Exception as error:  # noqa: BLE001 - recorded on the job
                failure = failure_of(error)
                logger.warning(
                    "Job %s attempt %d failed: %s",
                    job_id,
                    attempt,
                    failure.code,
                    exc_info=error,
                )
                if failure.code == "provider_unavailable" and (
                    attempt < self.max_attempts
                ):
                    delay = self.retry_seconds * 2 ** (attempt - 1)
                    requeued = await self.store.update_attempt(
                        job_id,
                        attempt,
                        status="queued",
                        lease_until=utc_now() + timedelta(seconds=delay),
                    )
                    if requeued:
                        self.start(job_id, llm, delay)
                    else:
                        logger.warning(
                            "Job %s attempt %d lost its lease", job_id, attempt
                        )
                    record_job(
                        time.monotonic() - started,
                        "requeued" if requeued else "lost",
                        pipeline,
                    )
                    return
                result = {
                    "status": "failed",
                    "error_code": failure.code,
                    "error_detail": failure.detail,
                }
            finally:
                keeper.cancel()
            stored = await self.store.update_attempt(
                job_id, attempt, finished_at=utc_now(), lease_until=None, **result
            )
            if not stored:
                logger.warning(
                    "Job %s attempt %d lost its lease: its result is dropped",
                    job_id,
                    attempt,
                )
            record_job(
                time.monotonic() - started,
                result["status"] if stored else "lost",
                pipeline,
            )

    async def _keep_lease(
        self, job_id: str, attempt: int, run: "asyncio.Task[None] | None"
    ) -> None:
        """Renew the claim on a running job; cancel its run once the claim is lost.

        A renewal that fails (a locked database) is tried again at the next
        turn; the claim is lost when the job is no longer this attempt's.
        """
        while True:
            await asyncio.sleep(self.lease_seconds / 3)
            try:
                kept = await self.store.update_attempt(
                    job_id,
                    attempt,
                    lease_until=utc_now() + timedelta(seconds=self.lease_seconds),
                )
            except Exception:
                logger.exception("Renewing the lease of job %s failed", job_id)
                continue
            if not kept:
                if run is not None:
                    run.cancel()
                return

    async def _run_pipeline(self, job: JobRecord, llm: ChatModel) -> dict[str, Any]:
        upload = await self.store.document(job.document_id)
        if upload is None:
            raise JobFailed("job_failed", "The job's document is gone")
        data = await self.files.get(_document_key(upload.id))
        doc = await extract_file(data, upload.filename, registry=self.registry)
        if len(doc.to_markdown()) > settings.max_content_chars:
            raise JobFailed(
                "document_too_large",
                f"The document has more than {settings.max_content_chars} characters",
            )
        spec = PipelineSpec.model_validate(job.pipeline)
        estimate = self.registry.estimate_tokens(spec, doc)
        await self.store.update_attempt(job.id, job.attempts, estimated_tokens=estimate)
        if estimate > settings.job_max_tokens:
            raise JobFailed(
                "token_budget_exceeded",
                f"The job needs about {estimate} tokens, "
                f"more than JOB_MAX_TOKENS ({settings.job_max_tokens})",
            )
        artifact = await run_steps(
            self.registry.resolve(spec),
            doc,
            RunContext(
                llm=llm,
                emit=await self._emitter(job.id),
                llm_concurrency=settings.llm_concurrency,
            ),
        )
        outputs = []
        for export_format in spec.exports:
            exporter = self.registry.exporter(export_format)
            try:
                body = await _collect(exporter.export(artifact))
            except Exception as error:
                raise JobFailed(
                    "export_failed", f"The {export_format} export failed"
                ) from error
            await self.files.put(_output_key(job.id, job.attempts, export_format), body)
            outputs.append(
                {
                    "format": export_format,
                    "media_type": exporter.media_type,
                    "size": len(body),
                }
            )
        logger.info("Job %s succeeded with %d warnings", job.id, len(artifact.warnings))
        return {
            "status": "succeeded",
            "warnings": artifact.warnings,
            "usage": asdict(TokenUsage.from_counts(artifact.usage)),
            "outputs": outputs,
        }
