import json
import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core.logger import request_id
from src.core.telemetry import count_error

access_log = logging.getLogger("access")
logger = logging.getLogger(__name__)

# A caller's X-Request-ID is kept only when it is short and plain, so it can
# neither forge log lines nor bloat them.
SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def route_template(scope: Scope) -> str:
    """The template of the route that matched, as `/jobs/{job_id}`.

    An id in the path would give the access line's `route` one value per id.
    A router's prefix is not in its routes' templates: it is the part of the
    path before the route's own. The path itself when no route matched.
    """
    path: str = scope["path"]
    template = getattr(scope.get("route"), "path_format", None)
    if not isinstance(template, str):
        return path
    try:
        own_part = template.format(**scope.get("path_params", {}))
    except (KeyError, IndexError, ValueError):
        return template
    return (
        path.removesuffix(own_part) + template if path.endswith(own_part) else template
    )


class RequestIdMiddleware:
    """Bind a request id to every log line of the request, and return it.

    Reads X-Request-ID, or makes one, and logs one access line at the end. A
    plain ASGI middleware, so the id stays bound while a streaming response
    sends its body.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        given = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        rid = given if SAFE_REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        token = request_id.set(rid)
        started = time.perf_counter()
        status = 500
        started_response = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, started_response
            if message["type"] == "http.response.start":
                status, started_response = message["status"], True
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-request-id"
                ]
                message["headers"] = [*headers, (b"x-request-id", rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            # Logged here, while the id is bound; the outer error middleware
            # would log it after, without one. Then answered like other errors.
            logger.exception("Unhandled error on %s %s", scope["method"], scope["path"])
            if started_response:
                raise
            count_error("internal_error", 500)
            body = json.dumps(
                {"code": "internal_error", "detail": "Internal server error"}
            ).encode()
            await send_with_id(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            route = route_template(scope)
            access_log.info(
                "%s %s %d",
                scope["method"],
                scope["path"],
                status,
                extra={
                    "route": f"{scope['method']} {route}",
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            request_id.reset(token)
