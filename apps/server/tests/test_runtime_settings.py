from fastapi.testclient import TestClient

import main
from src.core.config import Settings, settings
from src.services.openai import OpenAIService


def test_openai_key_is_hidden_in_the_settings_repr(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")

    shown = repr(Settings())

    assert "sk-must-not-leak" not in shown
    assert "openai_api_key=SecretStr('**********')" in shown


def test_empty_base_url_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "")

    assert Settings().openai_base_url is None


def test_openai_llm_model_is_another_name_for_openai_model(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_LLM_MODEL", "model-from-llm-name")

    assert Settings().openai_model == "model-from-llm-name"


def test_openai_model_wins_when_both_names_are_set(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "model-from-openai-model")
    monkeypatch.setenv("OPENAI_LLM_MODEL", "model-from-llm-name")

    assert Settings().openai_model == "model-from-openai-model"


def test_an_empty_openai_model_does_not_hide_openai_llm_model(monkeypatch):
    # OPENAI_MODEL= in .env counts as unset, like any empty variable.
    monkeypatch.setenv("OPENAI_MODEL", "")
    monkeypatch.setenv("OPENAI_LLM_MODEL", "model-from-llm-name")

    assert Settings().openai_model == "model-from-llm-name"


def test_without_either_name_there_is_no_model(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_LLM_MODEL", raising=False)

    assert Settings().openai_model is None


def test_llm_timeout_and_retries_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")

    loaded = Settings()

    assert (loaded.llm_timeout_seconds, loaded.llm_max_retries) == (12.5, 0)


def test_llm_defaults_bound_every_call():
    defaults = Settings()

    assert (defaults.llm_timeout_seconds, defaults.llm_max_retries) == (60, 2)


def test_openai_client_uses_the_configured_timeout_and_retries(monkeypatch):
    monkeypatch.setattr(settings, "llm_timeout_seconds", 7.0)
    monkeypatch.setattr(settings, "llm_max_retries", 1)

    client = OpenAIService().client

    assert (client.timeout, client.max_retries) == (7.0, 1)
    assert client.api_key == "test-key"


def test_openai_client_uses_the_configured_endpoint(monkeypatch):
    monkeypatch.setattr(settings, "openai_base_url", "http://llm.example.test/v1")

    client = OpenAIService().client

    assert str(client.base_url) == "http://llm.example.test/v1/"


def test_prod_app_hides_the_api_docs(monkeypatch):
    monkeypatch.setattr(settings, "env", "prod")
    client = TestClient(main.create_app())

    for path in ["/docs", "/redoc", "/openapi.json", "/"]:
        assert client.get(path, follow_redirects=False).status_code == 404, path
    assert client.get("/healthz").status_code == 200


def test_dev_app_serves_the_api_docs():
    client = TestClient(main.create_app())

    assert client.get("/openapi.json").status_code == 200
    assert client.get("/", follow_redirects=False).headers["location"] == "/docs"
