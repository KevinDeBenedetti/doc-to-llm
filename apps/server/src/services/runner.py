"""One pipeline run on a document: its budget, its steps, its exports.

What a run costs and how it fails is decided here once, whatever starts it:
a job, or a route. The caller gets the document and owns what surrounds the
run (scheduling and storage for a job, the HTTP answer for a route).
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from src.core.config import settings
from src.core.plugins import PLUGINS, Registry
from src.domain.pipeline import PipelineSpec, run_steps
from src.domain.ports import (
    Artifact,
    ChatModel,
    Document,
    Emit,
    ExtractionError,
    RunContext,
    ignore_event,
)
from src.extractors.detect import UnsupportedType
from src.services.openai import ProviderError, ProviderUnavailable
from src.services.structured import InvalidReply


class RunFailed(Exception):
    """A run cannot finish: a stable `code` and an English `detail`."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


JOB_FAILED = RunFailed("job_failed", "The job failed")


def failure_of(error: Exception, otherwise: RunFailed = JOB_FAILED) -> RunFailed:
    """The code and message a caller sees for a run's error, never a provider's text.

    An error no rule names gets `otherwise`: each caller says what it was doing.
    """
    match error:
        case RunFailed():
            return error
        case ProviderUnavailable():
            return RunFailed("provider_unavailable", "LLM provider unavailable")
        case ProviderError():
            return RunFailed("provider_error", "LLM provider error")
        case InvalidReply():
            return RunFailed(
                "invalid_llm_reply",
                "The LLM replied twice without the expected JSON",
            )
        case ExtractionError() | UnsupportedType():
            return RunFailed("extraction_failed", str(error))
        case _:
            return otherwise


@dataclass(frozen=True)
class RunLimits:
    """How much one run may take: characters in, tokens spent, calls at once."""

    max_content_chars: int
    max_tokens: int
    llm_concurrency: int


def limits_from_settings() -> RunLimits:
    """The limits LLM_CONCURRENCY, MAX_CONTENT_CHARS and MAX_RUN_TOKENS set."""
    return RunLimits(
        max_content_chars=settings.max_content_chars,
        max_tokens=settings.max_run_tokens,
        llm_concurrency=settings.llm_concurrency,
    )


@dataclass(frozen=True)
class Export:
    format: str
    media_type: str
    body: bytes


@dataclass(frozen=True)
class RunResult:
    artifact: Artifact
    exports: list[Export]
    estimated_tokens: int


async def _ignore_estimate(tokens: int) -> None:
    """Default `on_estimate`: the caller keeps no record of it."""


async def run_pipeline(
    doc: Document,
    spec: PipelineSpec,
    llm: ChatModel,
    *,
    limits: RunLimits,
    emit: Emit = ignore_event,
    registry: Registry = PLUGINS,
    on_estimate: Callable[[int], Awaitable[None]] = _ignore_estimate,
) -> RunResult:
    """Run `spec`'s steps on `doc`, then each of its exports.

    The document's size and the run's token estimate are checked before any
    LLM call; `on_estimate` hears the estimate first, even when it is over.
    Raises RunFailed for those checks and for a failed export; any other
    error is the caller's to map, with `failure_of`.
    """
    estimate = _estimate(doc, spec, limits, registry)
    await on_estimate(estimate)
    _refuse_over_budget(estimate, limits)
    artifact = await run_steps(
        registry.resolve(spec),
        doc,
        RunContext(llm=llm, emit=emit, llm_concurrency=limits.llm_concurrency),
    )
    exports = []
    for export_format in spec.exports:
        exporter = registry.exporter(export_format)
        try:
            body = await _collect(exporter.export(artifact))
        except Exception as error:
            raise RunFailed(
                "export_failed", f"The {export_format} export failed"
            ) from error
        exports.append(Export(export_format, exporter.media_type, body))
    return RunResult(artifact, exports, estimate)


def check_limits(
    doc: Document,
    spec: PipelineSpec,
    *,
    limits: RunLimits,
    registry: Registry = PLUGINS,
) -> int:
    """The run's token estimate; RunFailed if the run would be refused.

    For a caller that must refuse before it starts answering (a stream):
    `run_pipeline` makes the same checks.
    """
    estimate = _estimate(doc, spec, limits, registry)
    _refuse_over_budget(estimate, limits)
    return estimate


def _estimate(
    doc: Document, spec: PipelineSpec, limits: RunLimits, registry: Registry
) -> int:
    if len(doc.to_markdown()) > limits.max_content_chars:
        raise RunFailed(
            "document_too_large",
            f"The document has more than {limits.max_content_chars} characters",
        )
    return registry.estimate_tokens(spec, doc)


def _refuse_over_budget(estimate: int, limits: RunLimits) -> None:
    if estimate > limits.max_tokens:
        raise RunFailed(
            "token_budget_exceeded",
            f"The run needs about {estimate} tokens, "
            f"more than MAX_RUN_TOKENS ({limits.max_tokens})",
        )


async def _collect(output: bytes | AsyncIterator[bytes]) -> bytes:
    if isinstance(output, bytes):
        return output
    return b"".join([chunk async for chunk in output])
