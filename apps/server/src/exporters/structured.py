"""The `json` and `jsonl` exporters: an artifact as data for another tool."""

import json
from typing import Any

from src.domain.ports import Artifact
from src.exporters.markdown import require_document


class JsonExporter:
    """The whole artifact: document (null without one), data, warnings, usage."""

    format = "json"
    media_type = "application/json"

    def export(self, artifact: Artifact) -> bytes:
        return (artifact.model_dump_json(indent=2) + "\n").encode("utf-8")


class JsonLinesExporter:
    """One JSON object a line: the chunks a `chunk` step made, else the blocks."""

    format = "jsonl"
    media_type = "application/x-ndjson"

    def export(self, artifact: Artifact) -> bytes:
        chunks = artifact.data.get("chunks")
        rows: list[Any] = (
            chunks
            if isinstance(chunks, list) and chunks
            else [
                {
                    "kind": block.kind,
                    "text": block.text,
                    "level": block.level,
                    "page": block.page,
                }
                for block in require_document(artifact, self.format).blocks
            ]
        )
        return "".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in rows
        ).encode("utf-8")
