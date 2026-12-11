"""The `chunk` processor: a document cut into chunks by its structure, as data.

For the steps that work on pieces (a map-reduce summary, retrieval,
embeddings). No LLM call. The document passes through unchanged, so a later
step still runs on it; the chunks describe it as it was at this step.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from src.domain.document import Document
from src.domain.ports import Artifact, RunContext, params_of
from src.markdown.chunking import CHUNK_SIZE, chunk_document


class ChunkParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # At least 100: a 200,000-character document makes at most a few thousand
    # chunks. At most 100,000: a chunk stays a piece of a document.
    max_chars: Annotated[int, Field(ge=100, le=100_000)] = CHUNK_SIZE


class Chunk:
    name = "chunk"
    params_model = ChunkParams

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, ChunkParams)
        chunks, warnings = chunk_document(doc, params.max_chars)
        return Artifact(document=doc, data={"chunks": chunks}, warnings=warnings)
