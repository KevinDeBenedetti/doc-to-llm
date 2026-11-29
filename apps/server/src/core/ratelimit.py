import hashlib
import math
import time
from collections.abc import Callable

from fastapi import Security, status

from src.core.config import settings
from src.core.errors import ApiError
from src.core.security import api_key_header

WINDOW_SECONDS = 60


class RateLimiter:
    """Count requests per API key in fixed one-minute windows.

    The counts live in this process: each worker of a multi-worker server
    keeps its own, so the reverse proxy should limit too in production.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.windows: dict[str, tuple[float, int]] = {}

    def hit(self, key: str, limit: int) -> float | None:
        """Count one request; return the seconds to wait when over `limit`."""
        # Keyed by a digest: the table never holds a key itself.
        bucket = hashlib.sha256(key.encode()).hexdigest()
        now = self.clock()
        start, count = self.windows.get(bucket, (now, 0))
        if now - start >= WINDOW_SECONDS:
            start, count = now, 0
        if count >= limit:
            return start + WINDOW_SECONDS - now
        self.windows[bucket] = (start, count + 1)
        return None

    def reset(self) -> None:
        self.windows.clear()


limiter = RateLimiter()


async def rate_limit(key: str | None = Security(api_key_header)) -> None:
    """Answer 429 once a key has sent RATE_LIMIT_PER_MINUTE requests this minute.

    Runs after `require_api_key`, so only valid keys are counted.
    """
    limit = settings.rate_limit_per_minute
    if limit <= 0:
        return
    wait = limiter.hit(key or "", limit)
    if wait is not None:
        raise ApiError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            "Rate limit exceeded",
            headers={"Retry-After": str(max(1, math.ceil(wait)))},
        )
