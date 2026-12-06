"""The provider's own error text and the endpoint URL never reach a caller.

The real OpenAI SDK runs against an httpx MockTransport, so its own error
mapping is what the service sees.
"""

import asyncio
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

import main
from src.services import vitepress
from src.services.openai import OpenAIService, ProviderError, ProviderUnavailable
from tests.conftest import API_KEY

BASE_URL = "http://llm.internal.example.test/v1"
SECRET_TEXT = "Incorrect API key provided: sk-abc***xyz"


def refuse_connection(request):
    raise httpx.ConnectError("connection refused", request=request)


def answer_401(request):
    return httpx.Response(401, json={"error": {"message": SECRET_TEXT}})


def answer_models(request):
    return httpx.Response(
        200,
        json={
            "object": "list",
            "data": [{"id": "m", "object": "model", "created": 1, "owned_by": "me"}],
        },
    )


def service_with(handler) -> OpenAIService:
    service = OpenAIService()
    service.base_url = BASE_URL
    service.client = AsyncOpenAI(
        api_key="test-key",
        base_url=BASE_URL,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return service


@pytest.fixture
def provider(use_llm):
    """Serve the routes a real client behind a mocked transport."""
    return lambda handler: use_llm(service_with(handler))


@pytest.fixture
def client():
    return TestClient(main.app, headers={"X-API-Key": API_KEY})


@pytest.mark.parametrize("handler", [refuse_connection, answer_401])
def test_unhealthy_provider_reports_only_its_status(client, provider, handler):
    provider(handler)

    response = client.get("/openai/health")

    assert response.json() == {"status": "unhealthy"}
    assert "internal.example" not in response.text
    assert "sk-abc" not in response.text


def test_healthy_provider_reports_the_model_count_without_the_url(client, provider):
    provider(answer_models)

    response = client.get("/openai/health")

    assert response.json() == {"status": "healthy", "models_available": 1}


def test_unhealthy_detail_is_logged_server_side(client, provider, caplog):
    provider(refuse_connection)
    caplog.set_level(logging.WARNING)

    client.get("/openai/health")

    assert "Connection error" in caplog.text


def test_models_when_the_provider_is_down_gets_503(client, provider):
    provider(refuse_connection)

    response = client.get("/openai/models")

    assert response.status_code == 503
    assert response.json()["code"] == "provider_unavailable"


def test_models_when_the_provider_refuses_gets_502_without_its_text(client, provider):
    provider(answer_401)

    response = client.get("/openai/models")

    assert response.status_code == 502
    assert response.json()["code"] == "provider_error"


def test_service_errors_keep_their_cause():
    service = service_with(refuse_connection)

    with pytest.raises(ProviderUnavailable) as error:
        asyncio.run(service.chat_completion(messages=[]))

    assert error.value.__cause__ is not None
    assert issubclass(ProviderUnavailable, ProviderError)


def test_format_warning_does_not_carry_the_provider_error(client, provider):
    provider(answer_401)

    response = client.post(
        "/format/doc/text", json={"content": "# Titre", "clean": False}
    )

    assert response.status_code == 200
    assert "sk-abc" not in response.text
    assert len(response.json()["warnings"]) == 1


def time_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


def answer_429(request):
    return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})


def completion(finish_reason):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": finish_reason,
                        "message": {"role": "assistant", "content": " Texte amélioré "},
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                },
            },
        )

    return handler


@pytest.mark.parametrize("handler", [time_out, answer_429])
def test_timeout_and_provider_rate_limit_mean_unavailable(client, provider, handler):
    provider(handler)

    response = client.get("/openai/models")

    assert response.status_code == 503
    assert response.json()["code"] == "provider_unavailable"


def test_completion_through_the_sdk_is_enhanced_and_counted():
    from src.services.usage import TokenUsage

    usage = TokenUsage()

    text = asyncio.run(
        vitepress.enhance_chunk(service_with(completion("stop")), "Texte", usage)
    )

    assert text == "Texte amélioré"
    assert (usage.prompt_tokens, usage.completion_tokens) == (11, 7)


def test_completion_cut_by_the_token_limit_is_dropped_but_counted():
    from src.services.usage import TokenUsage

    usage = TokenUsage()

    text = asyncio.run(
        vitepress.enhance_chunk(service_with(completion("length")), "Texte", usage)
    )

    assert text is None
    assert usage.total_tokens == 18


def test_completion_without_a_configured_model_is_a_provider_error(monkeypatch):
    service = service_with(completion("stop"))
    service.model = None

    with pytest.raises(
        ProviderError, match="Neither OPENAI_MODEL nor OPENAI_LLM_MODEL is set"
    ):
        asyncio.run(service.chat_completion(messages=[]))


def test_health_check_tries_once_so_probes_stay_fast():
    calls = []

    def answer_500(request):
        calls.append(request)
        return httpx.Response(500, json={"error": {"message": "down"}})

    service = service_with(answer_500)
    service.client = service.client.with_options(max_retries=2)

    health = asyncio.run(service.health_check())

    assert health == {"status": "unhealthy"}
    assert len(calls) == 1
