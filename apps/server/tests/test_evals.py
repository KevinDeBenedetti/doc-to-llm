"""The evaluation's checks and runner, offline: the real run is `make eval`."""

import asyncio
import json

from evals.chunks import evaluate as evaluate_chunks
from evals.chunks import fence_lines
from evals.run import (
    DOCS_DIR,
    containers_kept,
    evaluate,
    fences_kept,
    frontmatter_unchanged,
    sections_kept,
)
from evals.summaries import evaluate as evaluate_summaries
from src.services.vitepress import CHUNK_SIZE, split_into_chunks

DOC = "---\ntitle: T\n---\n# T\n\n```sh\nmake\n```\n\n::: tip\nx\n:::"


def test_checks_pass_on_an_unchanged_structure():
    reworded = DOC.replace("x", "a clearer x")

    assert fences_kept(DOC, reworded)
    assert frontmatter_unchanged(DOC, reworded)
    assert sections_kept(DOC, reworded)
    assert containers_kept(DOC, reworded)


def test_checks_catch_each_broken_structure():
    assert not fences_kept(DOC, DOC.replace("```\n\n", "\n\n"))
    assert not frontmatter_unchanged(DOC, DOC.replace("title: T", "title: U"))
    assert not sections_kept(DOC, DOC + "\n\n## Added")
    assert not containers_kept(DOC, DOC.replace(":::", ""))


def test_a_heading_or_container_inside_code_is_not_structure():
    # A Markdown example in a code block, as a model added to fr-glossaire.md.
    with_example = DOC + "\n\n```md\n# Not a section\n\n::: tip\n:::\n```"

    assert sections_kept(DOC, with_example)
    assert containers_kept(DOC, with_example)
    assert not fences_kept(DOC, with_example)


def test_a_code_block_indented_into_a_list_is_still_code():
    # The same example, nested in a list item by the model: four more spaces.
    before = "# T\n\n```md\n::: tip\n:::\n```"
    after = "# T\n\n- An example:\n\n    ```md\n    ::: tip\n    :::\n    ```"

    assert fences_kept(before, after)
    assert containers_kept(before, after)


def test_runner_checks_every_document_in_its_language(ai):
    results = asyncio.run(evaluate(ai))

    assert len(results) == 6
    # One call per document: the full-size one still goes in a single chunk.
    assert len(ai.prompts) == len(results)
    # The fake upper-cases the document, which breaks the frontmatter only.
    assert {tuple(r.failed) for r in results if r.name.startswith("en-q")} == {
        ("frontmatter",)
    }
    assert any("language with code en" in s for s in ai.systems)
    assert any("language with code fr" in s for s in ai.systems)


def test_one_document_fills_most_of_a_chunk():
    # So `make eval` reaches the reply limit of a full chunk with a real model.
    full = [
        path.name
        for path in DOCS_DIR.glob("*.md")
        if len(path.read_text()) >= 0.9 * CHUNK_SIZE
        and len(split_into_chunks(path.read_text())) == 1
    ]

    assert full


def test_chunking_the_evaluation_documents_cuts_no_fence():
    results = evaluate_chunks()

    assert [result for result in results if result.cut] == []
    # The check proves something only on documents that hold code and are cut.
    assert any(result.fences and result.chunks > 1 for result in results)


class SummaryLLM:
    """Replies to each summarizing call with one point citing `section`."""

    def __init__(self, section):
        self.section = section

    async def chat_completion(self, messages, model=None, **kwargs):
        point = {"text": "A point.", "sections": [self.section]}
        content = json.dumps({"summary": "Short.", "points": [point]})
        return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}


def test_summaries_pass_when_short_and_citing_the_sources_sections():
    results = asyncio.run(evaluate_summaries(FirstHeadingLLM()))

    assert len(results) == 6
    assert [r.failed for r in results] == [[]] * 6
    assert all(r.summary_words < r.source_words for r in results)


def test_a_summary_citing_a_section_the_source_lacks_fails():
    results = asyncio.run(evaluate_summaries(SummaryLLM("Not a heading")))

    assert all(
        r.failed
        and r.failed[0].startswith("warning: ")
        and "Not a heading" in r.failed[0]
        for r in results
    )


class FirstHeadingLLM(SummaryLLM):
    """Cites the first section the request offers."""

    def __init__(self):
        super().__init__(None)

    async def chat_completion(self, messages, model=None, **kwargs):
        sections = messages[1]["content"].split("Sections: ", 1)[1].split("\n", 1)[0]
        self.section = json.loads(sections)[0]
        return await super().chat_completion(messages, model, **kwargs)


def test_rewrites_are_checked_on_every_document(ai):
    from evals.rewrites import evaluate as evaluate_rewrites

    results = asyncio.run(evaluate_rewrites(ai))

    assert len(results) == 6
    # The fake upper-cases: a chunk holding code comes back changed, so the
    # step keeps it as its source and warns, which fails the document.
    quickstart = next(r for r in results if r.name.startswith("en-q"))
    assert quickstart.failed == [
        "warning: Rewrite changed a code block on chunk 1/1, source text kept"
    ]


class ExtractionLLM:
    """Replies to an extraction with the given limits."""

    def __init__(self, limits):
        self.limits = limits

    async def chat_completion(self, messages, model=None, **kwargs):
        content = json.dumps({"limits": self.limits})
        return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}


def test_an_extraction_of_the_documents_limits_passes():
    from evals.extractions import evaluate as evaluate_extraction

    limits = [{"variable": "MAX_UPLOAD_BYTES", "default": "10 MiB"}]

    result = asyncio.run(evaluate_extraction(ExtractionLLM(limits)))

    assert result.failed == []
    assert result.value == {"limits": limits}


def test_an_extraction_naming_a_variable_the_document_lacks_fails():
    from evals.extractions import evaluate as evaluate_extraction

    limits = [{"variable": "MAX_WIDGETS", "default": "3"}]

    result = asyncio.run(evaluate_extraction(ExtractionLLM(limits)))

    assert result.failed == ["MAX_WIDGETS is not in the document"]


def test_a_fence_line_counts_at_any_indentation():
    assert fence_lines("```sh\nmake") == 1
    assert fence_lines("- Install:\n  ```sh\n  make\n  ```") == 2
