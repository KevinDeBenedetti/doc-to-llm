"""Check an extraction from a real document with the configured LLM (`make eval`).

Extracts the limits of evals/docs/en-configuration.md against a JSON Schema,
as the `extract` step does. It fails when the reply never validates (asked
twice), or when a limit names a variable the document does not have.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.core.config import settings
from src.domain.document import SourceInfo
from src.domain.ports import ChatModel
from src.extractors.markdown import MIME_TYPE, markdown_document
from src.processors.extract import (
    ExtractParams,
    extract_value,
    schema_errors,
    schema_validator,
)
from src.services.structured import InvalidReply

DOC = Path(__file__).parent / "docs" / "en-configuration.md"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "limits": {
            "type": "array",
            "description": "Each row of the limits table",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "variable": {"type": "string"},
                    "default": {"type": "string"},
                },
                "required": ["variable", "default"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["limits"],
}


@dataclass
class ExtractionResult:
    name: str
    value: Any
    failed: list[str]


async def evaluate(llm: ChatModel, path: Path = DOC) -> ExtractionResult:
    raw = path.read_bytes()
    source = SourceInfo(
        filename=path.name,
        mime=MIME_TYPE,
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
    )
    doc = markdown_document(raw.decode(), source)
    params = ExtractParams.model_validate({"schema": SCHEMA})
    try:
        value, _ = await extract_value(llm, doc, params, settings.llm_concurrency)
    except InvalidReply:
        return ExtractionResult(path.name, None, ["invalid reply, twice"])
    failed = schema_errors(schema_validator(SCHEMA), value)
    text = doc.to_markdown()
    failed += [
        f"{row['variable']} is not in the document"
        for row in value.get("limits", [])
        if row["variable"].strip("`") not in text
    ]
    return ExtractionResult(path.name, value, failed)
