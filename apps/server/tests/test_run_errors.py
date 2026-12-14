"""A run's failure answered over HTTP: the job's code, a status per code."""

import pytest

from src.routes.errors import api_error_of
from src.services.openai import ProviderError, ProviderUnavailable
from src.services.runner import RunFailed
from src.services.structured import InvalidReply


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (ProviderUnavailable("down"), 503, "provider_unavailable"),
        (ProviderError("bad key"), 502, "provider_error"),
        (InvalidReply("summarize/v1"), 502, "invalid_llm_reply"),
        (RunFailed("token_budget_exceeded", "too many"), 413, "token_budget_exceeded"),
        (RunFailed("document_too_large", "too long"), 413, "document_too_large"),
        (RunFailed("export_failed", "no docx"), 500, "export_failed"),
    ],
)
def test_a_known_failure_keeps_its_code_on_every_path(error, status, code):
    answer = api_error_of(error, code="translation_failed", detail="Translation failed")

    assert (answer.status_code, answer.code) == (status, code)


def test_an_unexpected_error_gets_the_routes_own_code():
    answer = api_error_of(
        RuntimeError("boom"), code="translation_failed", detail="Translation failed"
    )

    assert (answer.status_code, answer.code) == (500, "translation_failed")
    assert answer.detail == "Translation failed"
