import asyncio

from src.domain.pipeline import PipelineSpec
from src.services.extraction import extract_markdown
from src.services.runner import limits_from_settings, run_pipeline
from src.services.vitepress import clean_document
from tests.conftest import FakeAIService

DOC = "# Titre\n\nUn paragraphe.\n\n::: tip\nAstuce\n:::"


def test_translate_then_vitepress_format_run_in_one_pipeline():
    spec = PipelineSpec.model_validate(
        {
            "steps": [
                {
                    "processor": "translate",
                    "params": {"source_language": "fr", "target_language": "en"},
                },
                {"processor": "vitepress-format", "params": {"language": "en"}},
            ],
            "exports": ["vitepress"],
        }
    )
    events = []

    async def emit(event):
        events.append(event)

    async def run():
        doc = await extract_markdown(DOC)
        limits = limits_from_settings()
        return await run_pipeline(doc, spec, FakeAIService(), limits=limits, emit=emit)

    artifact = asyncio.run(run()).artifact

    # The fake translates by upper-casing; formatting then runs on that.
    assert artifact.document.to_markdown() == clean_document(DOC.upper(), "en")
    assert artifact.data["prompt"] == "translate/v1"
    assert artifact.usage["total_tokens"] == 5
    assert [e["status"] for e in events] == ["vitepress_done", "utilities_done"]


def test_closing_the_format_stream_cancels_the_pending_llm_calls():
    from src.services.pipeline import iter_format_document

    ten_chunks = "\n\n".join(f"Partie{i} " + "x" * 2000 for i in range(10))
    ai = FakeAIService()

    async def leave_early():
        doc = await extract_markdown(ten_chunks)
        events = iter_format_document(ai, doc, clean=False)
        assert (await anext(events))["status"] == "start"
        assert (await anext(events))["status"] == "ai_starting"
        await events.aclose()
        await asyncio.sleep(0.1)  # time for ten calls, had they gone on

    asyncio.run(leave_early())

    assert len(ai.chunks) < 10
