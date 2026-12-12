import asyncio
import hashlib
import io

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.plugins import PLUGINS, DuplicatePlugin, Registry, UnknownPlugin
from src.domain.pipeline import PipelineSpec
from src.domain.ports import Artifact, ExtractOptions, RunContext
from src.exporters.vitepress import VitePressExporter
from src.extractors.markdown import MarkdownExtractor
from tests.conftest import FakeAIService

DOC = "# Titre\n\nUn paragraphe.\n\n```python\nprint(1)\n\n\nprint(2)\n```\n\n\n- a\n- b\n"


def extract(text, filename="doc.md"):
    return asyncio.run(
        MarkdownExtractor().extract(
            io.BytesIO(text.encode()), ExtractOptions(filename=filename)
        )
    )


def run(processor, doc, params, llm=None, **context):
    events = []

    async def emit(event):
        events.append(event)

    ctx = RunContext(llm=llm or FakeAIService(), emit=emit, **context)
    artifact = asyncio.run(PLUGINS.processor(processor).run(doc, params, ctx))
    return artifact, events


def params(processor, **values):
    return PLUGINS.processor(processor).params_model(**values)


# Lines of Markdown-ish text, blank lines and fences included.
markdownish = st.lists(
    st.sampled_from(
        ["", "", " ", "# H", "## H2", "text", "- item", "```", "~~~", "|a|"]
    )
    # An upload is UTF-8 bytes: no lone surrogate, which UTF-8 cannot encode.
    | st.text(
        alphabet=st.characters(codec="utf-8", exclude_characters="\r"), max_size=8
    ),
    max_size=30,
).map("\n".join)


@given(markdownish)
def test_markdown_round_trips_exactly(text):
    assert extract(text).to_markdown() == text


def test_markdown_blocks_follow_the_structure():
    doc = extract(DOC)

    assert [block.kind for block in doc.blocks] == [
        "heading",
        "paragraph",
        "code",
        "list",
    ]
    assert doc.blocks[0].text == "Titre"
    assert doc.blocks[0].level == 1
    # A blank line inside fenced code does not cut the block.
    assert "print(2)" in doc.blocks[2].markdown


def test_markdown_source_is_described():
    doc = extract("é", filename="notes.md")

    assert doc.source.filename == "notes.md"
    assert doc.source.mime == "text/markdown"
    assert doc.source.size == 2
    assert doc.source.sha256 == hashlib.sha256("é".encode()).hexdigest()


def test_non_utf8_markdown_is_refused():
    with pytest.raises(ValueError, match="UTF-8"):
        asyncio.run(MarkdownExtractor().extract(io.BytesIO(b"\xff"), ExtractOptions()))


def test_vitepress_format_processor_reports_its_two_stages():
    _, events = run("vitepress-format", extract(DOC), params("vitepress-format"))

    assert [e["status"] for e in events] == ["vitepress_done", "utilities_done"]


def test_enhance_processor_names_its_prompt_and_reports_progress():
    artifact, events = run("enhance", extract("Texte. " * 10), params("enhance"))

    assert artifact.data["prompt"] == "enhance/v2"
    assert events[0]["status"] == "ai_starting"
    assert events[-1]["status"] == "ai_done"


def test_enhance_processor_reports_warnings():
    artifact, _ = run("enhance", extract("FAIL here"), params("enhance"))

    assert artifact.document.to_markdown() == "FAIL here"
    assert len(artifact.warnings) == 1


def test_translate_params_require_valid_language_codes():
    with pytest.raises(ValidationError):
        params("translate", source_language="French", target_language="en")


def test_vitepress_exporter_writes_the_document_as_utf8_markdown():
    doc = extract("# É")

    assert VitePressExporter().export(Artifact(document=doc)) == "# É".encode()


def test_vitepress_exporter_needs_a_document():
    with pytest.raises(ValueError, match="document"):
        VitePressExporter().export(Artifact(data={"x": 1}))


def test_registry_resolves_a_spec_with_validated_params():
    spec = PipelineSpec.model_validate(
        {
            "steps": [
                {
                    "processor": "translate",
                    "params": {"source_language": "fr", "target_language": "en"},
                },
                {"processor": "vitepress-format"},
            ],
            "exports": ["vitepress"],
        }
    )

    steps = PLUGINS.resolve(spec)

    assert [processor.name for processor, _ in steps] == [
        "translate",
        "vitepress-format",
    ]
    assert steps[0][1].target_language == "en"


@pytest.mark.parametrize(
    "spec",
    [
        {"steps": [{"processor": "classify"}], "exports": ["vitepress"]},
        {"steps": [{"processor": "enhance"}], "exports": ["pdf"]},
    ],
)
def test_registry_refuses_unknown_plugins(spec):
    with pytest.raises(UnknownPlugin):
        PLUGINS.resolve(PipelineSpec.model_validate(spec))


def test_registry_refuses_invalid_params():
    spec = PipelineSpec.model_validate(
        {
            "steps": [{"processor": "enhance", "params": {"language": "French!"}}],
            "exports": ["vitepress"],
        }
    )

    with pytest.raises(ValidationError):
        PLUGINS.resolve(spec)


def test_registry_finds_extractors_by_mime_type():
    assert PLUGINS.extractor_for("text/markdown").name == "markdown"
    assert PLUGINS.extractor_for("application/pdf").name == "pdf"
    with pytest.raises(UnknownPlugin):
        PLUGINS.extractor_for("application/zip")


def test_registry_refuses_two_plugins_with_one_name():
    with pytest.raises(DuplicatePlugin):
        Registry(
            extractors=[MarkdownExtractor(), MarkdownExtractor()],
            processors=[],
            exporters=[],
        )


def test_capabilities_route_lists_the_migrated_plugins(client):
    response = client.get("/capabilities")

    assert response.status_code == 200
    body = response.json()
    assert [e["name"] for e in body["extractors"]] == [
        "markdown",
        "pdf",
        "docx",
        "pptx",
        "xlsx",
        "html",
    ]
    assert body["extractors"][1]["mime_types"] == ["application/pdf"]
    assert "text/markdown" in body["extractors"][0]["mime_types"]
    assert [p["name"] for p in body["processors"]] == [
        "vitepress-format",
        "enhance",
        "translate",
        "chunk",
        "summarize",
        "rewrite",
        "extract",
    ]
    translate = body["processors"][2]
    assert set(translate["params"]["required"]) == {
        "source_language",
        "target_language",
    }
    assert body["exporters"] == [
        {"format": "vitepress", "media_type": "text/markdown; charset=utf-8"},
        {"format": "markdown", "media_type": "text/markdown; charset=utf-8"},
        {"format": "text", "media_type": "text/plain; charset=utf-8"},
        {"format": "json", "media_type": "application/json"},
        {"format": "jsonl", "media_type": "application/x-ndjson"},
        {"format": "html", "media_type": "text/html; charset=utf-8"},
        {
            "format": "docx",
            "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        },
    ]


def test_capabilities_route_needs_an_api_key(client):
    response = client.get("/capabilities", headers={"X-API-Key": ""})

    assert response.status_code == 401


# Ten paragraphs of about 2,000 characters: one chunk each.
TEN_CHUNKS = "\n\n".join(f"Partie{i} " + "x" * 2000 for i in range(10))


@pytest.mark.parametrize(
    ("step", "values"),
    [
        ("enhance", {}),
        ("translate", {"source_language": "fr", "target_language": "en"}),
        ("rewrite", {"tone": "plain", "language": "fr"}),
    ],
)
def test_a_step_runs_at_most_the_contexts_llm_concurrency_calls_at_once(step, values):
    ai = FakeAIService()

    run(step, extract(TEN_CHUNKS), params(step, **values), llm=ai, llm_concurrency=2)

    assert len(ai.chunks) == 10
    assert ai.max_in_flight == 2
