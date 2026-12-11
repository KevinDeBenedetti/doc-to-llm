import hashlib
import hmac
import logging

from fastapi import Request, Security, status
from fastapi.security import APIKeyHeader

from src.core.config import settings
from src.core.errors import ApiError
from src.core.telemetry import mark_caller

logger = logging.getLogger(__name__)

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def key_digest(key: str) -> str:
    """Who holds a key, where it is stored: its SHA-256, never the key itself."""
    return hashlib.sha256(key.encode()).hexdigest()


async def require_api_key(
    request: Request, key: str | None = Security(api_key_header)
) -> str:
    """Refuse the request with a 401 unless X-API-Key is one of API_KEYS.

    Each refusal is logged, so key guessing and stale client keys show; the
    record says whether the key was missing or wrong, never any part of it.
    Returns the accepted key's digest: what a caller creates is its own.
    """
    # Compare as bytes, against every key, in constant time: timing reveals
    # nothing, and a non-ASCII header is refused instead of raising.
    given = (key or "").encode()
    matches = [
        hmac.compare_digest(given, allowed.get_secret_value().encode())
        for allowed in settings.api_keys
    ]
    if not key or not any(matches):
        reason = "missing" if not key else "wrong"
        client = request.client.host if request.client else None
        logger.warning(
            "API key %s: %s %s from %s",
            reason,
            request.method,
            request.url.path,
            client,
            extra={
                "reason": reason,
                "method": request.method,
                "path": request.url.path,
                "client": client,
            },
        )
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "invalid_api_key",
            "Invalid or missing API key",
        )
    digest = key_digest(key)
    mark_caller(digest)
    return digest
