"""The textual exports: Markdown, plain text, JSON and JSON Lines (#138).

Golden files under tests/golden/: `every_kind.md` holds every block kind; the
others are what it exports to, compared byte for byte.
"""

import json
from pathlib import Path
from uuid import UUID

import pytest

from src.core.plugins import PLUGINS
from src.domain.document import SourceInfo
from src.domain.ports import Artifact
from src.extractors.markdown import markdown_document
from src.markdown.chunking import chunk_document

GOLDEN = Path(__file__).parent / "golden"
MARKDOWN = (GOLDEN / "every_kind.md").read_text()
SOURCE = SourceInfo(
    filename="every_kind.md", mime="text/markdown", sha256="0" * 64, size=0
)


def every_kind():
    doc = markdown_document(MARKDOWN, SOURCE)
    # A fixed id, so the JSON export does not change from run to run.
    return doc.model_copy(update={"id": UUID(int=1), "metadata": {"title": "Guide"}})


def export(export_format, artifact):
    return PLUGINS.exporter(export_format).export(artifact)


@pytest.mark.parametrize("export_format", ["markdown", "vitepress"])
def test_the_markdown_exports_give_back_the_markdown(export_format):
    assert export(export_format, Artifact(document=every_kind())) == MARKDOWN.encode()


@pytest.mark.parametrize(
    ("export_format", "golden"),
    [
        ("text", "every_kind.txt"),
        ("json", "every_kind.json"),
        ("jsonl", "every_kind.jsonl"),
    ],
)
def test_each_export_matches_its_golden_file(export_format, golden):
    artifact = Artifact(
        document=every_kind(),
        warnings=["A chunk kept its source"],
        usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    )

    assert export(export_format, artifact) == (GOLDEN / golden).read_bytes()


def test_jsonl_writes_the_chunks_when_a_step_made_them():
    doc = every_kind()
    chunks, _ = chunk_document(doc, 100)

    exported = export("jsonl", Artifact(document=doc, data={"chunks": chunks}))

    assert exported == (GOLDEN / "every_kind.chunks.jsonl").read_bytes()


def test_json_writes_an_artifact_without_a_document():
    exported = export("json", Artifact(data={"answer": 42}))

    assert json.loads(exported) == {
        "document": None,
        "data": {"answer": 42},
        "warnings": [],
        "usage": {},
    }


@pytest.mark.parametrize("export_format", ["markdown", "vitepress", "text", "jsonl"])
def test_an_export_that_needs_a_document_refuses_an_artifact_without_one(
    export_format,
):
    with pytest.raises(ValueError, match="needs a document"):
        export(export_format, Artifact(data={"answer": 42}))


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("**_both_** marks", "both marks"),
        ("a_b_c and snake_case_name", "a_b_c and snake_case_name"),
        ("see <https://example.com>", "see https://example.com"),
        (r"\*not emphasis\*", "*not emphasis*"),
        ("`*kept*` as code", "*kept* as code"),
        ("[a](https://x.com/foo_(bar)) after", "a after"),
        ("[`code`](https://x.com) link", "code link"),
        (r"a \` b `c`", "a ` b c"),
        ("> > nested quote", "nested quote"),
        ("**bold\nacross lines**", "bold\nacross lines"),
        ("Before\n\n***\n\nAfter", "Before\n\nAfter"),
    ],
)
def test_plain_text_drops_inline_markup_only(markdown, text):
    doc = markdown_document(markdown, SOURCE)

    exported = export("text", Artifact(document=doc)).decode()

    assert exported == text + "\n"


@pytest.mark.parametrize("chunks", [[], {"not": "a list"}])
def test_jsonl_writes_the_blocks_without_a_list_of_chunks(chunks):
    doc = markdown_document("# Title", SOURCE)

    exported = export("jsonl", Artifact(document=doc, data={"chunks": chunks}))

    assert json.loads(exported) == {
        "kind": "heading",
        "text": "Title",
        "level": 1,
        "page": None,
    }


def test_an_empty_document_exports_no_text():
    doc = markdown_document("", SOURCE)

    assert export("text", Artifact(document=doc)) == b""
