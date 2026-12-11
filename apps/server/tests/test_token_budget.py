"""A job's LLM spend, estimated before its first call and bounded (#131)."""

from src.core.plugins import PLUGINS
from src.domain.document import SourceInfo
from src.domain.pipeline import PipelineSpec, Step
from src.extractors.markdown import markdown_document
from src.processors.enhance import Enhance, EnhanceParams
from src.processors.translate import Translate, TranslateParams
from src.services.vitepress import reply_budget, split_into_chunks
from tests.test_jobs import TRANSLATE_STEP, finished, start_job, upload

LONG = ("# Part\n\n" + "A sentence of the guide that goes on. " * 120 + "\n\n") * 6
ENHANCE_STEP = {"processor": "enhance", "params": {"language": "en"}}


def doc_of(text):
    source = SourceInfo(
        filename="guide.md", mime="text/markdown", sha256="0" * 64, size=0
    )
    return markdown_document(text, source)


def test_an_estimate_covers_every_chunks_prompt_and_reply():
    doc = doc_of(LONG)
    chunks = split_into_chunks(doc.to_markdown())
    replies = sum(reply_budget(chunk) for chunk in chunks)

    enhance = Enhance().estimate_tokens(doc, EnhanceParams(language="en"))
    translate = Translate().estimate_tokens(
        doc, TranslateParams(source_language="en", target_language="fr")
    )

    assert len(chunks) > 1
    # The reply budgets, plus prompts at least as long as the chunks they carry.
    for estimate in (enhance, translate):
        assert estimate > replies + len(LONG) // 3


def test_a_pipeline_without_llm_steps_is_estimated_at_nothing():
    spec = PipelineSpec(
        steps=[Step(processor="vitepress-format")], exports=["markdown"]
    )

    assert PLUGINS.estimate_tokens(spec, doc_of(LONG)) == 0


def test_a_pipelines_estimate_is_its_steps_sum():
    doc = doc_of(LONG)
    spec = PipelineSpec(
        steps=[Step(**ENHANCE_STEP), Step(**TRANSLATE_STEP)], exports=["markdown"]
    )

    assert PLUGINS.estimate_tokens(spec, doc) == Enhance().estimate_tokens(
        doc, EnhanceParams(language="en")
    ) + Translate().estimate_tokens(
        doc, TranslateParams(source_language="en", target_language="fr")
    )


def test_a_job_within_the_budget_runs_and_reports_its_estimate(jobs_client, ai):
    document_id = upload(jobs_client).json()["document_id"]

    job_id = start_job(jobs_client, document_id, steps=[ENHANCE_STEP]).json()["job_id"]

    job = finished(jobs_client, job_id)
    assert job["status"] == "succeeded"
    assert job["estimated_tokens"] > 0
    assert ai.prompts


def test_a_job_over_the_budget_fails_before_any_llm_call(jobs_client, ai, monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "job_max_tokens", 100)
    document_id = upload(jobs_client).json()["document_id"]

    job_id = start_job(jobs_client, document_id, steps=[ENHANCE_STEP]).json()["job_id"]

    job = finished(jobs_client, job_id)
    assert job["status"] == "failed"
    assert job["error"]["code"] == "token_budget_exceeded"
    assert "100" in job["error"]["detail"]
    assert job["estimated_tokens"] > 100
    assert job["attempts"] == 1
    assert ai.prompts == []


def test_a_job_without_llm_steps_is_estimated_at_nothing(jobs_client):
    document_id = upload(jobs_client).json()["document_id"]

    job_id = start_job(jobs_client, document_id).json()["job_id"]

    assert finished(jobs_client, job_id)["estimated_tokens"] == 0
