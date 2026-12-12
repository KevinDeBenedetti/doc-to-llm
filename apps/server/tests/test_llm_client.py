import asyncio
import io
import json

import pytest
from fastapi.testclient import TestClient

import main
from src.core.config import settings
from src.services.translate import TranslateService
from tests.conftest import API_KEY, FakeAIService

# Ten paragraphs of about 2,000 characters: one chunk each.
TEN_CHUNKS = "\n\n".join(f"Partie{i} " + "x" * 2000 for i in range(10))


class CountedService(FakeAIService):
    """A fake that counts how many were built and closed."""

    built = 0
    closed = 0

    def __init__(self):
        super().__init__()
        CountedService.built += 1

    async def aclose(self):
        CountedService.closed += 1


def test_one_client_per_process_closed_on_shutdown(monkeypatch):
    monkeypatch.setattr(main, "OpenAIService", CountedService)
    monkeypatch.setattr(CountedService, "built", 0)
    monkeypatch.setattr(CountedService, "closed", 0)

    with TestClient(main.create_app(), headers={"X-API-Key": API_KEY}) as client:
        for _ in range(3):
            assert client.get("/openai/health").status_code == 200
        client.post("/format/doc/text", json={"content": "Texte", "clean": False})
        assert (CountedService.built, CountedService.closed) == (1, 0)

    assert CountedService.closed == 1


@pytest.fixture
def stream(client):
    def run(content):
        response = client.post(
            "/format/doc/text/stream", json={"content": content, "clean": False}
        )
        return [json.loads(line) for line in response.text.splitlines()]

    return run


def test_chunks_run_at_most_llm_concurrency_at_once_in_order(client, ai, monkeypatch):
    monkeypatch.setattr(settings, "llm_concurrency", 3)

    response = client.post(
        "/format/doc/text/markdown", json={"content": TEN_CHUNKS, "clean": False}
    )

    assert len(ai.chunks) == 10
    assert ai.max_in_flight == 3
    parts = [line.split(" ")[0] for line in response.text.split("\n\n")]
    assert parts == [f"PARTIE{i}" for i in range(10)]


def test_concurrency_of_one_runs_chunks_one_by_one(client, ai, monkeypatch):
    monkeypatch.setattr(settings, "llm_concurrency", 1)

    client.post("/format/doc/text", json={"content": TEN_CHUNKS, "clean": False})

    assert ai.max_in_flight == 1


def test_progress_reaches_100_and_names_the_failed_chunk(stream, ai):
    content = TEN_CHUNKS.replace("Partie3 ", "Partie3 FAIL ")

    events = stream(content)

    progress = [e["progress"] for e in events]
    assert progress == sorted(progress)
    assert events[-1]["progress"] == 100
    assert [e["status"] for e in events].count("ai_processing") == 10
    assert events[-1]["result"]["warnings"] == [
        "Enhancement failed on chunk 4/10, source text kept"
    ]
    assert "Partie3 FAIL" in events[-1]["result"]["formatted_content"]


def test_translation_runs_chunks_concurrently_in_order(ai):
    service = TranslateService(ai, model_name="m", concurrency=4)

    result = asyncio.run(service.translate_markdown(TEN_CHUNKS, "fr", "en"))

    assert ai.max_in_flight == 4
    parts = [p.split(" ")[0] for p in result.content.split("\n\n")]
    assert parts == [f"PARTIE{i}" for i in range(10)]
    assert set(ai.models) == {"m"}


def test_failed_translation_chunk_keeps_its_source_and_warns(ai):
    content = TEN_CHUNKS.replace("Partie5 ", "Partie5 FAIL ")

    result = asyncio.run(TranslateService(ai).translate_markdown(content, "fr", "en"))

    parts = result.content.split("\n\n")
    assert parts[5].startswith("Partie5 FAIL ")
    assert parts[4].startswith("PARTIE4")
    assert result.warnings == ["Translation failed on chunk 6/10, source text kept"]


def test_translation_replies_are_capped_by_the_chunk_size(ai):
    from src.markdown.chunking import reply_budget

    asyncio.run(TranslateService(ai).translate_markdown(TEN_CHUNKS, "fr", "en"))

    chunk = TEN_CHUNKS.split("\n\n")[0]
    assert ai.kwargs[0]["max_tokens"] == reply_budget(chunk)


def test_enhancement_replies_are_capped_by_the_chunk_size(ai):
    from src.markdown.chunking import reply_budget
    from src.services.usage import TokenUsage
    from src.services.vitepress import enhance_chunk

    chunk = "Texte. " * 400
    asyncio.run(enhance_chunk(ai, chunk, TokenUsage()))

    assert ai.kwargs[0]["max_tokens"] == reply_budget(chunk)


def test_provider_failure_during_translation_gets_503(client, ai):
    from src.services.openai import ProviderUnavailable

    ai.error = ProviderUnavailable("down")
    data = {"source_language": "fr", "target_language": "en"}
    files = {"file": ("doc.md", b"FAIL", "text/markdown")}

    response = client.post("/translate-file", files=files, data=data)

    assert response.status_code == 503
    assert response.json()["code"] == "provider_unavailable"


class SlowService(FakeAIService):
    """Fails "FAIL" chunks at once; the others answer after 0.2 s."""

    def __init__(self, error):
        super().__init__()
        self.error = error
        self.finished = []

    async def chat_completion(self, messages, model=None, **kwargs):
        prompt = messages[-1]["content"]
        if "FAIL" not in prompt:
            await asyncio.sleep(0.2)
            self.finished.append(prompt)
        return self.reply(messages, model)


def test_systemic_provider_error_cancels_the_pending_translation_calls():
    from src.services.openai import ProviderError

    service = SlowService(ProviderError("bad key"))
    content = TEN_CHUNKS.replace("Partie0 ", "Partie0 FAIL ")
    translate = TranslateService(service, concurrency=10)

    async def run():
        with pytest.raises(ProviderError):
            await translate.translate_markdown(content, "fr", "en")
        await asyncio.sleep(0.3)  # time for the others, were they still running

    asyncio.run(run())
    assert service.finished == []


def test_systemic_provider_error_cancels_the_pending_enhancement_calls():
    from src.core.plugins import PLUGINS
    from src.domain.ports import ExtractOptions, RunContext
    from src.extractors.markdown import MarkdownExtractor
    from src.services.openai import ProviderError

    service = SlowService(ProviderError("bad key"))
    content = TEN_CHUNKS.replace("Partie0 ", "Partie0 FAIL ")
    enhance = PLUGINS.processor("enhance")

    async def run():
        doc = await MarkdownExtractor().extract(
            io.BytesIO(content.encode()), ExtractOptions()
        )
        ctx = RunContext(llm=service, llm_concurrency=10)
        artifact = await enhance.run(doc, enhance.params_model(), ctx)
        await asyncio.sleep(0.3)  # time for the others, were they still running
        return artifact

    artifact = asyncio.run(run())
    assert service.finished == []
    assert artifact.warnings == [
        "Enhancement stopped: the AI provider refused the call"
    ]


def test_one_unavailable_translation_chunk_keeps_its_source(ai):
    from src.services.openai import ProviderUnavailable

    ai.error = ProviderUnavailable("429 after retries")
    content = TEN_CHUNKS.replace("Partie2 ", "Partie2 FAIL ")

    result = asyncio.run(TranslateService(ai).translate_markdown(content, "fr", "en"))

    assert result.content.split("\n\n")[2].startswith("Partie2 FAIL")
    assert result.warnings == ["Translation failed on chunk 3/10, source text kept"]


def test_systemic_provider_error_during_translation_gets_502(client, ai):
    from src.services.openai import ProviderError

    ai.error = ProviderError("bad key")
    data = {"source_language": "fr", "target_language": "en"}
    files = {"file": ("doc.md", b"FAIL", "text/markdown")}

    response = client.post("/translate-file", files=files, data=data)

    assert response.status_code == 502
    assert response.json()["code"] == "provider_error"


def test_one_unavailable_enhancement_chunk_is_named(stream, ai):
    from src.services.openai import ProviderUnavailable

    ai.error = ProviderUnavailable("timeout")
    events = stream(TEN_CHUNKS.replace("Partie7 ", "Partie7 FAIL "))

    assert events[-1]["result"]["warnings"] == [
        "Enhancement failed on chunk 8/10, source text kept"
    ]
    assert "PARTIE6" in events[-1]["result"]["formatted_content"]
