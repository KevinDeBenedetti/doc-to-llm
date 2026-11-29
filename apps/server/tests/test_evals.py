"""The evaluation's checks and runner, offline: the real run is `make eval`."""

import asyncio

from evals.run import (
    containers_kept,
    evaluate,
    fences_kept,
    frontmatter_unchanged,
    sections_kept,
)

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


def test_runner_checks_every_document_in_its_language(ai):
    results = asyncio.run(evaluate(ai))

    assert len(results) == 5
    # The fake upper-cases the document, which breaks the frontmatter only.
    assert {tuple(r.failed) for r in results if r.name.startswith("en-q")} == {
        ("frontmatter",)
    }
    assert any("language with code en" in s for s in ai.systems)
    assert any("language with code fr" in s for s in ai.systems)
