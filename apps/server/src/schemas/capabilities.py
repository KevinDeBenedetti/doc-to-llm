from typing import Any

from pydantic import BaseModel


class ExtractorInfo(BaseModel):
    name: str
    mime_types: list[str]


class ProcessorInfo(BaseModel):
    name: str
    # The JSON Schema of the processor's params.
    params: dict[str, Any]


class ExporterInfo(BaseModel):
    format: str
    media_type: str


class Capabilities(BaseModel):
    extractors: list[ExtractorInfo]
    processors: list[ProcessorInfo]
    exporters: list[ExporterInfo]
