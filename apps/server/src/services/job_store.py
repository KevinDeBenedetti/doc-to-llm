"""Documents, jobs and their progress events in a SQL database (#86, #129).

Through SQLAlchemy Core: SQLite in the API process for now; the same tables run on PostgreSQL once
jobs move to workers (#133). Every row belongs to an owner, the digest of
the API key that created it.
"""

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    delete,
    exists,
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateTable

# queued → running → succeeded or failed.
JobState = Literal["queued", "running", "succeeded", "failed"]

metadata = MetaData()

documents = Table(
    "documents",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("owner", String(64), nullable=False),
    Column("filename", Text, nullable=False),
    Column("mime", String(255), nullable=False),
    Column("size", Integer, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("owner", String(64), nullable=False),
    Column("document_id", String(32), ForeignKey("documents.id"), nullable=False),
    Column("status", String(16), nullable=False),
    Column("pipeline", JSON, nullable=False),
    Column("warnings", JSON, nullable=False),
    Column("usage", JSON, nullable=False),
    Column("outputs", JSON, nullable=False),
    Column("error_code", String(64)),
    Column("error_detail", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    # Runs claimed so far (#130).
    Column("attempts", Integer, nullable=False, default=0, server_default="0"),
    # Running: until when the process running it holds it, renewed while it
    # runs. Queued: when it may run again after a retry. None otherwise.
    Column("lease_until", DateTime(timezone=True)),
    # The tokens its LLM steps may spend, estimated after extraction (#131).
    Column("estimated_tokens", Integer),
)

# The progress events a job's steps emitted, numbered from 1 in order (#129).
job_events = Table(
    "job_events",
    metadata,
    Column(
        "job_id",
        String(32),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("seq", Integer, primary_key=True),
    Column("event", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _fields(row: RowMapping) -> dict[str, Any]:
    """A row's values; SQLite gives datetimes back without their zone, UTC."""
    return {
        key: value.replace(tzinfo=UTC)
        if isinstance(value, datetime) and value.tzinfo is None
        else value
        for key, value in row.items()
    }


@dataclass(frozen=True)
class DocumentRecord:
    id: str
    owner: str
    filename: str
    mime: str
    size: int
    sha256: str
    created_at: datetime


@dataclass(frozen=True)
class JobRecord:
    id: str
    owner: str
    document_id: str
    status: JobState
    # The PipelineSpec as JSON.
    pipeline: dict[str, Any]
    created_at: datetime
    warnings: list[str] = field(default_factory=list)
    # Tokens spent: prompt_tokens, completion_tokens, total_tokens.
    usage: dict[str, int] = field(default_factory=dict)
    # One {"format", "media_type", "size"} per export written.
    outputs: list[dict[str, Any]] = field(default_factory=list)
    error_code: str | None = None
    error_detail: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    attempts: int = 0
    lease_until: datetime | None = None
    estimated_tokens: int | None = None


class JobStore:
    """Rows of documents and jobs; `owned_*` lookups see one owner's only."""

    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(url)

    async def create_schema(self) -> None:
        """Create the tables missing; safe when several workers start at once."""
        async with self.engine.begin() as connection:
            for table in metadata.sorted_tables:
                await connection.execute(CreateTable(table, if_not_exists=True))

    async def close(self) -> None:
        await self.engine.dispose()

    async def add_document(self, record: DocumentRecord) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(insert(documents).values(**asdict(record)))

    async def document(self, document_id: str) -> DocumentRecord | None:
        return await self._document(documents.c.id == document_id)

    async def owned_document(
        self, owner: str, document_id: str
    ) -> DocumentRecord | None:
        return await self._document(
            documents.c.id == document_id, documents.c.owner == owner
        )

    async def update_document(self, document_id: str, **values: Any) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                update(documents).where(documents.c.id == document_id).values(**values)
            )

    async def delete_expired_jobs(self, cutoff: datetime, limit: int) -> list[str]:
        """Delete up to `limit` jobs that finished before `cutoff`, with their events.

        The ids of the jobs deleted: rows another process deleted first are
        not counted. SQLite enforces no cascade unless asked, so the events go
        by hand.
        """
        expired = and_(
            jobs.c.status.in_(("succeeded", "failed")), jobs.c.finished_at < cutoff
        )
        async with self.engine.begin() as connection:
            result = await connection.execute(
                select(jobs.c.id).where(expired).limit(limit)
            )
            job_ids = list(result.scalars())
            if not job_ids:
                return []
            await connection.execute(
                delete(job_events).where(job_events.c.job_id.in_(job_ids))
            )
            result = await connection.execute(
                delete(jobs).where(jobs.c.id.in_(job_ids), expired).returning(jobs.c.id)
            )
            return list(result.scalars())

    async def delete_expired_documents(
        self, cutoff: datetime, limit: int = 500
    ) -> list[str]:
        """Delete up to `limit` documents uploaded before `cutoff` that no job uses.

        The ids of the documents deleted. The delete checks again that no job
        uses one, so a job submitted since the purge looked keeps its document.
        """
        unused = ~exists().where(jobs.c.document_id == documents.c.id)
        expired = and_(documents.c.created_at < cutoff, unused)
        async with self.engine.begin() as connection:
            result = await connection.execute(
                select(documents.c.id).where(expired).limit(limit)
            )
            document_ids = list(result.scalars())
            if not document_ids:
                return []
            result = await connection.execute(
                delete(documents)
                .where(documents.c.id.in_(document_ids), expired)
                .returning(documents.c.id)
            )
            return list(result.scalars())

    async def add_job(self, record: JobRecord) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(insert(jobs).values(**asdict(record)))

    async def job(self, job_id: str) -> JobRecord | None:
        return await self._job(jobs.c.id == job_id)

    async def owned_job(self, owner: str, job_id: str) -> JobRecord | None:
        return await self._job(jobs.c.id == job_id, jobs.c.owner == owner)

    async def update_job(self, job_id: str, **values: Any) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                update(jobs).where(jobs.c.id == job_id).values(**values)
            )

    async def claim(self, job_id: str, lease_until: datetime, now: datetime) -> bool:
        """Take a job to run, in one conditional update: True when this caller won it.

        A job is free when queued and due, or running on an expired lease. The
        claim sets it running, counts an attempt and holds it until
        `lease_until`.
        """
        free = or_(
            and_(
                jobs.c.status == "queued",
                or_(jobs.c.lease_until.is_(None), jobs.c.lease_until <= now),
            ),
            and_(jobs.c.status == "running", jobs.c.lease_until < now),
        )
        async with self.engine.begin() as connection:
            result = await connection.execute(
                update(jobs)
                .where(jobs.c.id == job_id, free)
                .values(
                    status="running",
                    attempts=jobs.c.attempts + 1,
                    lease_until=lease_until,
                    started_at=now,
                )
            )
        return result.rowcount == 1

    async def update_attempt(self, job_id: str, attempt: int, **values: Any) -> bool:
        """Update a job its `attempt` still runs; False once another took it."""
        async with self.engine.begin() as connection:
            result = await connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == job_id,
                    jobs.c.status == "running",
                    jobs.c.attempts == attempt,
                )
                .values(**values)
            )
        return result.rowcount == 1

    async def stopped_jobs(self, now: datetime) -> list[JobRecord]:
        """Jobs to take up: queued (due now or later), or running on an expired lease."""
        async with self.engine.connect() as connection:
            result = await connection.execute(
                select(jobs).where(
                    or_(
                        jobs.c.status == "queued",
                        and_(jobs.c.status == "running", jobs.c.lease_until < now),
                    )
                )
            )
            return [JobRecord(**_fields(row)) for row in result.mappings()]

    async def fail_stopped(self, job_id: str, now: datetime, **values: Any) -> bool:
        """Fail a job still running on an expired lease; False when it is not."""
        async with self.engine.begin() as connection:
            result = await connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == job_id,
                    jobs.c.status == "running",
                    jobs.c.lease_until < now,
                )
                .values(status="failed", lease_until=None, finished_at=now, **values)
            )
        return result.rowcount == 1

    async def last_event(self, job_id: str) -> int:
        """The number of a job's last stored event, 0 without one."""
        async with self.engine.connect() as connection:
            result = await connection.execute(
                select(func.max(job_events.c.seq)).where(job_events.c.job_id == job_id)
            )
            return result.scalar_one() or 0

    async def add_event(self, job_id: str, seq: int, event: dict[str, Any]) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                insert(job_events).values(
                    job_id=job_id, seq=seq, event=event, created_at=utc_now()
                )
            )

    async def events(
        self, job_id: str, after: int = 0
    ) -> list[tuple[int, dict[str, Any]]]:
        """A job's events numbered past `after`, in order, as (seq, event)."""
        async with self.engine.connect() as connection:
            result = await connection.execute(
                select(job_events.c.seq, job_events.c.event)
                .where(job_events.c.job_id == job_id, job_events.c.seq > after)
                .order_by(job_events.c.seq)
            )
            return [(row.seq, row.event) for row in result]

    async def _document(self, *conditions: Any) -> DocumentRecord | None:
        async with self.engine.connect() as connection:
            result = await connection.execute(select(documents).where(*conditions))
            row = result.mappings().first()
        return DocumentRecord(**_fields(row)) if row else None

    async def _job(self, *conditions: Any) -> JobRecord | None:
        async with self.engine.connect() as connection:
            result = await connection.execute(select(jobs).where(*conditions))
            row = result.mappings().first()
        return JobRecord(**_fields(row)) if row else None
