import asyncio
import atexit
import os
import shutil
import tempfile

import pytest

# Settings require an API key at import time; tests never reach the network.
os.environ.setdefault("OPENAI_API_KEY", "test-key")
os.environ.setdefault("OPENAI_MODEL", "test-model")
os.environ.setdefault("API_KEYS", "test-api-key,second-api-key")
# An app the tests start writes its documents and jobs here, never in a real
# DATA_DIR; the directory goes when the run ends.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="doc-to-llm-tests-")
atexit.register(shutil.rmtree, os.environ["DATA_DIR"], ignore_errors=True)

# The key the test clients send in X-API-Key.
API_KEY = "test-api-key"


class FakeAIService:
    """Stands in for OpenAIService: no network, records every call.

    It upper-cases the fenced document. A chunk containing "CUT", or every
    chunk once `finish_reason` is "length", comes back cut by the token limit;
    a chunk containing "FAIL" raises `error` (a RuntimeError by default).
    """

    def __init__(self, healthy=True, finish_reason="stop"):
        self.healthy = healthy
        self.finish_reason = finish_reason
        self.error = RuntimeError("fake provider failure")
        self.prompts = []  # user messages
        self.systems = []  # system messages
        self.chunks = []
        self.models = []  # the `model` of each call, None for OPENAI_MODEL
        self.kwargs = []  # the other arguments of each call
        self.health_checks = 0
        self.in_flight = 0
        self.max_in_flight = 0

    async def health_check(self):
        self.health_checks += 1
        if self.healthy:
            return {"status": "healthy", "models_available": 1}
        return {"status": "unhealthy"}

    async def aclose(self):
        pass

    async def get_models(self):
        return [{"id": "test-model"}]

    async def chat_completion(self, messages, model=None, **kwargs):
        self.kwargs.append(kwargs)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            # Yield to the loop, so concurrent calls really overlap.
            await asyncio.sleep(0.01)
            return self.reply(messages, model)
        finally:
            self.in_flight -= 1

    def reply(self, messages, model):
        system, prompt = messages[0]["content"], messages[-1]["content"]
        self.systems.append(system)
        self.prompts.append(prompt)
        self.models.append(model)
        chunk = prompt.split("<document>\n", 1)[1].rsplit("\n</document>", 1)[0]
        self.chunks.append(chunk)
        if "FAIL" in chunk:
            raise self.error
        cut = self.finish_reason == "length" or "CUT" in chunk
        return {
            "choices": [
                {
                    "finish_reason": "length" if cut else "stop",
                    "message": {
                        "content": chunk[:10].upper() if cut else chunk.upper()
                    },
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    """Each test starts with no request counted against any key."""
    from src.core.ratelimit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def use_llm(monkeypatch):
    """Serve `service` to the app's routes in place of the lifespan client."""
    # Imported here: the app modules read Settings, which needs the env above.
    import main
    from src.routes.deps import get_llm_service

    def use(service):
        monkeypatch.setitem(
            main.app.dependency_overrides, get_llm_service, lambda: service
        )
        return service

    return use


@pytest.fixture
def ai(use_llm):
    return use_llm(FakeAIService())


@pytest.fixture
def llm(ai):
    """The fake under its translation-test name."""
    return ai


@pytest.fixture
def client(ai):
    """A client of the app that sends a valid API key, with the LLM faked."""
    from fastapi.testclient import TestClient

    import main

    return TestClient(main.app, headers={"X-API-Key": API_KEY})


@pytest.fixture
def jobs_client(ai, monkeypatch, tmp_path):
    """A client of the started app, its documents and jobs in a fresh directory."""
    from fastapi.testclient import TestClient

    import main
    from src.core.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    with TestClient(main.app, headers={"X-API-Key": API_KEY}) as client:
        # A retry after an unavailable provider comes at once.
        main.app.state.jobs.retry_seconds = 0.01
        yield client
