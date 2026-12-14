"""One pipeline run, budget and exports included, without a route or a job."""

import asyncio

import pytest

from src.domain.document import SourceInfo
from src.domain.pipeline import PipelineSpec, Step
from src.extractors.markdown import markdown_document
from src.services.runner import RunFailed, RunLimits, run_pipeline
from tests.conftest import FakeAIService

SOURCE = SourceInfo(filename="guide.md", mime="text/markdown", sha256="0" * 64, size=0)
LONG = ("# Part\n\n" + "A sentence of the guide that goes on. " * 120 + "\n\n") * 6
ENHANCE = PipelineSpec(
    steps=[Step(processor="enhance", params={"language": "en"})],
    exports=["markdown"],
)
LIMITS = RunLimits(max_content_chars=200_000, max_tokens=500_000, llm_concurrency=4)


def run(text, spec=ENHANCE, limits=LIMITS, **options):
    doc = markdown_document(text, SOURCE)
    return asyncio.run(
        run_pipeline(doc, spec, FakeAIService(), limits=limits, **options)
    )


def test_a_run_returns_its_artifact_exports_and_estimate():
    result = run("# Guide\n\nSome text.")

    assert result.artifact.document.to_markdown() == "# GUIDE\n\nSOME TEXT."
    [export] = result.exports
    assert (export.format, export.body) == ("markdown", b"# GUIDE\n\nSOME TEXT.")
    assert result.estimated_tokens > 0


def test_a_run_over_the_token_budget_fails_before_any_call_and_says_its_estimate():
    heard = []

    async def on_estimate(tokens):
        heard.append(tokens)

    with pytest.raises(RunFailed) as failed:
        run(LONG, limits=RunLimits(200_000, 100, 4), on_estimate=on_estimate)

    assert failed.value.code == "token_budget_exceeded"
    [estimate] = heard
    assert estimate > 100


def test_a_document_over_the_size_limit_fails_before_any_call():
    with pytest.raises(RunFailed) as failed:
        run(LONG, limits=RunLimits(1000, 500_000, 4))

    assert failed.value.code == "document_too_large"
