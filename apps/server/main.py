import logging
import os
import time
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from src.core.config import settings
from src.core.cors import add_cors
from src.core.errors import ApiError, add_error_handlers, error_response
from src.core.logger import setup_logging
from src.core.ratelimit import rate_limit
from src.core.requests import RequestIdMiddleware
from src.core.security import require_api_key
from src.core.telemetry import flush_telemetry, setup_telemetry
from src.routes import capabilities, format, jobs, openai, translate
from src.services.jobs import JobService
from src.services.openai import OpenAIService, ProviderError, ProviderUnavailable

logger = logging.getLogger(__name__)

# The version of pyproject.toml, which the image copies next to this file.
VERSION = tomllib.loads((Path(__file__).parent / "pyproject.toml").read_text())[
    "project"
]["version"]


async def provider_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer 503 or 502 with a stable code; the provider's text stays in the logs."""
    logger.warning("%s %s: %s", request.method, request.url.path, exc, exc_info=exc)
    if isinstance(exc, ProviderUnavailable):
        return error_response(503, "provider_unavailable", "LLM provider unavailable")
    return error_response(502, "provider_error", "LLM provider error")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the LLM client and the job service of the process; close them on shutdown."""
    app.state.llm = OpenAIService()
    try:
        app.state.jobs = await JobService.open(
            Path(settings.data_dir), settings.job_concurrency, settings.job_max_attempts
        )
        try:
            # Jobs a stopped process left run on the app's LLM client.
            await app.state.jobs.recover(app.state.llm)
            app.state.jobs.watch(app.state.llm)
            app.state.jobs.keep_purging()
            yield
        finally:
            await app.state.jobs.close()
    finally:
        await app.state.llm.aclose()
        flush_telemetry()


def healthz() -> dict[str, str]:
    """Liveness: the process answers. No key, no I/O."""
    return {"status": "ok"}


# Readiness asks the provider at most this often; probes in between reuse it.
PROVIDER_CHECK_SECONDS = 30.0


async def readyz(request: Request) -> dict[str, str]:
    """Readiness: settings loaded and the LLM client created, so 503 before.

    `provider` is informative and cached: a provider outage hits every
    replica alike, so it does not take this one out of rotation.
    """
    state = request.app.state
    service = getattr(state, "llm", None)
    if service is None:
        raise ApiError(503, "not_ready", "The app has not started yet")
    now = time.monotonic()
    checked = getattr(state, "provider_checked", None)
    if checked is None or now - checked[0] >= PROVIDER_CHECK_SECONDS:
        health = await service.health_check()
        checked = state.provider_checked = (now, health["status"])
    return {"status": "ready", "provider": checked[1]}


def create_app() -> FastAPI:
    """Build the app from `settings`; ENV=prod leaves the API docs out."""
    docs = settings.env != "prod"
    app = FastAPI(
        title="doc-to-llm",
        description="A FastAPI application for document translation and language model interaction.",
        version=VERSION,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        lifespan=lifespan,
    )

    add_cors(app, settings.cors_origins)
    # Added last, so it wraps everything: CORS answers and errors get an id too.
    app.add_middleware(RequestIdMiddleware)
    add_error_handlers(app)
    app.add_exception_handler(ProviderError, provider_error_handler)

    # Every route that reaches the LLM requires a key from API_KEYS; the ones
    # that spend tokens are also rate limited per key, once the key is checked.
    protected = [Depends(require_api_key)]
    metered = [*protected, Depends(rate_limit)]
    app.include_router(
        openai.router, prefix="/openai", tags=["OpenAI"], dependencies=protected
    )
    app.include_router(
        capabilities.router, tags=["Capabilities"], dependencies=protected
    )
    app.include_router(translate.router, tags=["Translation"], dependencies=metered)
    app.include_router(
        format.router, prefix="/format", tags=["Format"], dependencies=metered
    )
    # Uploads and new jobs are metered; reading a job's status or output is not.
    app.include_router(jobs.write_router, tags=["Jobs"], dependencies=metered)
    app.include_router(jobs.read_router, tags=["Jobs"], dependencies=protected)

    if docs:

        @app.get("/", include_in_schema=False)
        def read_root() -> RedirectResponse:
            return RedirectResponse(url="/docs", status_code=302)

    app.get("/healthz", summary="Liveness check", tags=["Health"])(healthz)
    app.get("/readyz", summary="Readiness check", tags=["Health"])(readyz)
    # Read from the environment, as the OTLP exporter reads its own settings.
    setup_telemetry(app, os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    return app


setup_logging(log_file=settings.log_file)
app = create_app()
