"""The evaluation's checks and runner, offline: the real run is `make eval`."""

import asyncio

from evals.run import (
    DOCS_DIR,
    containers_kept,
    evaluate,
    fences_kept,
    frontmatter_unchanged,
    sections_kept,
)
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
