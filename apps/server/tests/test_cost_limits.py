import pytest
from fastapi.testclient import TestClient

import main
from src.core.config import Settings, settings
from tests.conftest import API_KEY


@pytest.fixture
def client(ai):
    return TestClient(main.app, headers={"X-API-Key": API_KEY})


def upload(content="Bonjour"):
    return {"file": ("doc.md", content.encode(), "text/markdown")}


def translate(client, content="Bonjour", **fields):
    data = {"source_language": "fr", "target_language": "en", **fields}
    return client.post("/translate-file", files=upload(content), data=data)


def test_model_outside_the_allow_list_gets_400_without_llm_call(client, llm):
    response = translate(client, model_name="gpt-most-expensive")

    assert response.status_code == 400
    assert "gpt-most-expensive" in response.json()["detail"]
    assert llm.models == []


def test_configured_model_is_allowed_without_listing_it(client, llm):
    response = translate(client, model_name="test-model")

    assert response.status_code == 200
    assert llm.models == ["test-model"]


def test_listed_model_is_allowed(client, llm, monkeypatch):
    monkeypatch.setattr(settings, "allowed_models", ["cheap-model"])

    response = translate(client, model_name="cheap-model")

    assert response.status_code == 200
    assert llm.models == ["cheap-model"]


def test_allowed_models_are_read_comma_separated(monkeypatch):
    monkeypatch.setenv("ALLOWED_MODELS", "a, b")

    assert Settings().allowed_models == ["a", "b"]


# Two pieces of the splitter's 3000 characters.
TWO_CHUNKS = "\n\n".join(["Paragraphe " + "x" * 2000] * 2)


@pytest.fixture
def small_budget(monkeypatch):
    # Enhancing or translating TWO_CHUNKS needs a few thousand tokens.
    monkeypatch.setattr(settings, "max_run_tokens", 100)


def test_translation_over_the_token_budget_gets_413_without_llm_call(
    client, llm, small_budget
):
    response = translate(client, TWO_CHUNKS)

    assert response.status_code == 413
    assert response.json()["code"] == "token_budget_exceeded"
    assert response.json()["detail"].endswith("more than MAX_RUN_TOKENS (100)")
    assert llm.models == []


@pytest.mark.parametrize("path", ["/format/doc", "/format/doc/stream"])
def test_format_over_the_token_budget_gets_413_without_llm_call(
    client, ai, small_budget, path
):
    response = client.post(path, files=upload(TWO_CHUNKS))

    assert response.status_code == 413
    assert response.json()["code"] == "token_budget_exceeded"
    assert ai.health_checks == 0
    assert ai.prompts == []


def test_format_text_over_the_token_budget_gets_413(client, ai, small_budget):
    response = client.post("/format/doc/text", json={"content": TWO_CHUNKS})

    assert response.status_code == 413
    assert ai.prompts == []


def test_format_without_enhancement_spends_nothing_of_the_budget(
    client, ai, small_budget
):
    response = client.post("/format/doc?enhance=false", files=upload(TWO_CHUNKS))

    assert response.status_code == 200


def test_document_within_the_token_budget_is_accepted(client, ai):
    response = client.post("/format/doc", files=upload(TWO_CHUNKS))

    assert response.status_code == 200
    assert len(ai.prompts) == 2


def test_job_max_tokens_still_sets_the_run_budget(monkeypatch):
    monkeypatch.setenv("JOB_MAX_TOKENS", "1234")

    assert Settings().max_run_tokens == 1234


def format_text(client, **headers):
    return client.post(
        "/format/doc/text",
        json={"content": "# Titre", "enhance": False},
        headers=headers,
    )


def test_key_over_the_rate_limit_gets_429_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)

    statuses = [format_text(client).status_code for _ in range(3)]
    refused = format_text(client)

    assert statuses == [200, 200, 429]
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["Retry-After"]) <= 60


def test_rate_limit_counts_each_key_apart(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    first = format_text(client)
    other_key = format_text(client, **{"X-API-Key": "second-api-key"})

    assert (first.status_code, other_key.status_code) == (200, 200)


def test_rate_limit_applies_to_translation(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    assert translate(client).status_code == 200
    assert translate(client).status_code == 429


def test_rate_limit_of_zero_turns_it_off(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    assert {format_text(client).status_code for _ in range(5)} == {200}


def test_refused_key_is_not_counted(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    format_text(client, **{"X-API-Key": "wrong"})

    assert format_text(client).status_code == 200


def test_rate_limit_window_reopens_after_a_minute():
    from src.core.ratelimit import RateLimiter

    now = [1000.0]
    limiter = RateLimiter(clock=lambda: now[0])

    assert limiter.hit("k", 1) is None
    assert limiter.hit("k", 1) == 60
    now[0] += 45
    assert limiter.hit("k", 1) == 15
    now[0] += 15
    assert limiter.hit("k", 1) is None


USAGE = {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10}


def test_translation_returns_its_token_usage(client):
    response = translate(client, TWO_CHUNKS)

    assert response.json()["usage"] == USAGE


def test_format_returns_its_token_usage(client):
    response = client.post("/format/doc", files=upload(TWO_CHUNKS))

    assert response.json()["usage"] == USAGE


def test_format_without_enhancement_uses_no_tokens(client):
    response = client.post("/format/doc?enhance=false", files=upload(TWO_CHUNKS))

    assert response.json()["usage"] == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }


def test_streamed_format_reports_usage_in_its_last_event(client):
    import json

    response = client.post("/format/doc/stream", files=upload(TWO_CHUNKS))
    last = json.loads(response.text.strip().splitlines()[-1])

    assert last["result"]["usage"] == USAGE


def test_token_usage_is_logged(client, caplog):
    caplog.set_level("INFO")

    translate(client, TWO_CHUNKS)

    assert "6 prompt + 4 completion tokens" in caplog.text
