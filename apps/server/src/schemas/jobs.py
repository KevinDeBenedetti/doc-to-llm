from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.domain.pipeline import PipelineSpec
from src.schemas.usage import Usage


class UploadedDocument(BaseModel):
    document_id: str
    filename: str
    mime: str = Field(description="The type read from the file's content")
    size: int = Field(description="Bytes")
    sha256: str


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    pipeline: PipelineSpec


class JobError(BaseModel):
    code: str = Field(description="Stable: match on it")
    detail: str


class JobOutput(BaseModel):
    format: str
    media_type: str
    size: int = Field(description="Bytes")
    url: str


class JobStatus(BaseModel):
    job_id: str
    document_id: str
    status: Literal["queued", "running", "succeeded", "failed"]
    pipeline: PipelineSpec
    warnings: list[str]
    usage: Usage
    error: JobError | None = Field(description="Why the job failed; null otherwise")
    outputs: list[JobOutput]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    estimated_tokens: int | None = Field(
        description="Tokens one attempt of its LLM steps may spend, estimated "
        "after extraction; null until then, and for a job that failed before"
    )
    attempts: int = Field(
        description="Runs the job was claimed for; `started_at` is the last one's start"
    )
