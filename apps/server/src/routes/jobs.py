"""Upload a document once, then run pipelines on it as jobs (#86).

Each document and job belongs to the API key that created it: another key
gets 404, as if it did not exist.
"""

import json
import re
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from src.core.errors import ApiError
from src.core.plugins import UnknownPlugin
from src.core.security import require_api_key
from src.domain.pipeline import PipelineSpec
from src.extractors.detect import TypeMismatch, UnsupportedType
from src.routes.deps import LLMService
from src.routes.uploads import BinaryUpload, read_binary_upload
from src.schemas.jobs import (
    JobError,
    JobOutput,
    JobRequest,
    JobStatus,
    UploadedDocument,
)
from src.schemas.usage import Usage
from src.services.job_store import JobRecord
from src.services.jobs import (
    DocumentNotFound,
    JobEnd,
    JobNotFinished,
    JobNotFound,
    JobService,
    OutputNotFound,
    ProgressEvent,
)

# Uploads and new jobs, which the app rate-limits; and the reads, which a
# client polls.
write_router = APIRouter()
read_router = APIRouter()


def get_job_service(request: Request) -> JobService:
    """The job service of the process, opened by the app's lifespan."""
    service: JobService = request.app.state.jobs
    return service


Jobs = Annotated[JobService, Depends(get_job_service)]
# The digest of the caller's key, which the router's dependency checked.
Owner = Annotated[str, Depends(require_api_key)]


def job_url(job_id: str) -> str:
    return f"/jobs/{job_id}"


def job_status(job: JobRecord) -> JobStatus:
    return JobStatus(
        job_id=job.id,
        document_id=job.document_id,
        status=job.status,
        pipeline=PipelineSpec.model_validate(job.pipeline),
        warnings=job.warnings,
        usage=Usage(**job.usage),
        error=JobError(code=job.error_code, detail=job.error_detail or "")
        if job.error_code
        else None,
        outputs=[
            JobOutput(**output, url=f"{job_url(job.id)}/outputs/{output['format']}")
            for output in job.outputs
        ],
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        attempts=job.attempts,
        estimated_tokens=job.estimated_tokens,
    )


def _params_problems(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, problem['loc'])) or 'params'}: {problem['msg']}"
        for problem in error.errors()
    )


@write_router.post(
    "/documents",
    status_code=status.HTTP_201_CREATED,
    summary="Upload a document for jobs",
)
async def upload_document(
    upload: Annotated[BinaryUpload, Depends(read_binary_upload)],
    jobs: Jobs,
    owner: Owner,
) -> UploadedDocument:
    """Store a file of a type an extractor reads, typed from its content."""
    try:
        record = await jobs.add_document(owner, upload.filename, upload.data)
    except TypeMismatch as error:
        raise ApiError(415, "type_mismatch", str(error)) from None
    except UnsupportedType as error:
        raise ApiError(415, "unsupported_type", str(error)) from None
    return UploadedDocument(
        document_id=record.id,
        filename=record.filename,
        mime=record.mime,
        size=record.size,
        sha256=record.sha256,
    )


@write_router.post(
    "/jobs", status_code=status.HTTP_202_ACCEPTED, summary="Run a pipeline as a job"
)
async def start_job(
    body: JobRequest,
    jobs: Jobs,
    owner: Owner,
    llm: LLMService,
    response: Response,
) -> JobStatus:
    """Queue the pipeline on an uploaded document; poll the job's URL for its end.

    The job runs in a task of the job service, not in FastAPI's background
    tasks, which would hold this request open until the job ends.
    """
    try:
        job = await jobs.submit(owner, body.document_id, body.pipeline)
    except DocumentNotFound:
        raise ApiError(404, "document_not_found", "No such document") from None
    except UnknownPlugin as error:
        raise ApiError(422, "unknown_plugin", str(error)) from None
    except ValidationError as error:
        raise ApiError(
            422, "invalid_params", f"Invalid params: {_params_problems(error)}"
        ) from None
    jobs.start(job.id, llm)
    response.headers["Location"] = job_url(job.id)
    return job_status(job)


@read_router.get("/jobs/{job_id}", summary="A job's status, usage and outputs")
async def get_job(job_id: str, jobs: Jobs, owner: Owner) -> JobStatus:
    try:
        return job_status(await jobs.job(owner, job_id))
    except JobNotFound:
        raise ApiError(404, "job_not_found", "No such job") from None


@read_router.get(
    "/jobs/{job_id}/outputs/{export_format}",
    summary="Download a job's export",
    response_class=Response,
)
async def get_output(
    job_id: str, export_format: str, jobs: Jobs, owner: Owner
) -> Response:
    try:
        output = await jobs.output(owner, job_id, export_format)
    except JobNotFound:
        raise ApiError(404, "job_not_found", "No such job") from None
    except JobNotFinished:
        raise ApiError(409, "job_not_finished", "The job has not finished") from None
    except OutputNotFound:
        raise ApiError(
            404, "output_not_found", f"The job wrote no {export_format} export"
        ) from None
    return Response(
        content=output.data,
        media_type=output.media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(output.filename)}",
            "X-Content-Type-Options": "nosniff",
        },
    )


# An event's number in Last-Event-ID: ASCII digits that SQLite can hold.
EVENT_NUMBER = re.compile(r"[0-9]{1,18}")


def sse_frame(event: ProgressEvent | JobEnd | None) -> str:
    """One Server-Sent Event; a comment line to keep the connection alive for None."""
    if event is None:
        return ": keep-alive\n\n"
    if isinstance(event, JobEnd):
        data = {"status": event.status, "error": event.error}
        return f"event: end\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    return f"id: {event.seq}\ndata: {json.dumps(event.data, ensure_ascii=False)}\n\n"


@read_router.get(
    "/jobs/{job_id}/events",
    summary="Follow a job's progress (Server-Sent Events)",
    response_class=StreamingResponse,
)
async def get_events(
    job_id: str,
    jobs: Jobs,
    owner: Owner,
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """The job's progress events, one `id:` each, then an `end` event with its status.

    After a reconnect, `Last-Event-ID` resumes after that event.
    """
    after = 0
    if last_event_id is not None:
        if EVENT_NUMBER.fullmatch(last_event_id) is None:
            raise ApiError(
                400, "invalid_last_event_id", "Last-Event-ID must be an event's number"
            )
        after = int(last_event_id)
    try:
        await jobs.job(owner, job_id)
    except JobNotFound:
        raise ApiError(404, "job_not_found", "No such job") from None

    async def frames() -> AsyncIterator[str]:
        async for event in jobs.events(job_id, after):
            yield sse_frame(event)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
