"""A pipeline run's failure, answered over HTTP with the code a job records."""

from src.core.errors import ApiError
from src.services.runner import RunFailed, failure_of

# The HTTP status of each code a run fails with; 500 for any other.
STATUS_OF = {
    "provider_unavailable": 503,
    "provider_error": 502,
    "invalid_llm_reply": 502,
    "extraction_failed": 422,
    "document_too_large": 413,
    "token_budget_exceeded": 413,
}


def api_error_of(error: Exception, *, code: str, detail: str) -> ApiError:
    """The answer to a run's `error`; `code` and `detail` when no rule names it."""
    failure = failure_of(error, otherwise=RunFailed(code, detail))
    return ApiError(STATUS_OF.get(failure.code, 500), failure.code, failure.detail)
