from fastapi import status

from src.core.config import settings
from src.core.errors import ApiError


def refuse_over_chunk_cap(chunk_count: int) -> None:
    """Answer 413 before any LLM call when a document needs too many chunks."""
    cap = settings.max_chunks_per_request
    if chunk_count > cap:
        raise ApiError(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "too_many_chunks",
            f"Document needs {chunk_count} chunks, "
            f"more than MAX_CHUNKS_PER_REQUEST ({cap})",
        )
