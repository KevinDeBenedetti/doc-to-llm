import asyncio
import io

import pytest
from pydantic import BaseModel, ValidationError

from src.domain.document import Block, Document, SourceInfo
from src.domain.pipeline import PipelineSpec, run_steps
from src.domain.ports import (
    Artifact,
    ChatModel,
    Exporter,
    ExtractOptions,
    Extractor,
    Processor,
    RunContext,
)

SOURCE = SourceInfo(filename="doc.md", mime="text/markdown", sha256="0" * 64, size=12)


def document(*blocks):
    return Document(source=SOURCE, blocks=list(blocks))


def test_blocks_render_to_markdown_in_reading_order():
    doc = document(
        Block(kind="heading", text="Intro", level=2),
        Block(kind="paragraph", text="Some text."),
        Block(kind="list", text="- one\n- two"),
    )

    assert doc.to_markdown() == "## Intro\n\nSome text.\n\n- one\n- two"


def test_a_heading_without_level_is_a_top_heading():
    assert document(Block(kind="heading", text="Title")).to_markdown() == "# Title"


def test_code_is_fenced_longer_than_any_fence_inside_it():
    code = "```python\nprint(1)\n```"

    rendered = document(Block(kind="code", text=code)).to_markdown()

    assert rendered == f"````\n{code}\n````"


def test_a_formula_is_a_display_math_block():
    assert document(Block(kind="formula", text="E = mc^2")).to_markdown() == (
        "$$\nE = mc^2\n$$"
    )


def test_a_block_keeps_its_source_markdown_when_it_has_one():
    # A Markdown input renders back exactly as it came (ADR 1).
    block = Block(kind="heading", text="Intro", level=2, markdown="Intro\n=====")

    assert document(block).to_markdown() == "Intro\n====="


def test_an_empty_document_renders_empty():
    assert document().to_markdown() == ""


def test_each_document_gets_its_own_id():
    assert document().id != document().id


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "heading", "text": "x", "level": 7},
        {"kind": "paragraph", "text": "x", "page": 0},
        {"kind": "sidebar", "text": "x"},
    ],
)
def test_invalid_blocks_are_rejected(fields):
    with pytest.raises(ValidationError):
        Block(**fields)


def test_a_source_hash_must_be_a_sha256():
    with pytest.raises(ValidationError):
        SourceInfo(filename="a", mime="text/plain", sha256="abc", size=1)


def test_a_pipeline_spec_reads_steps_and_exports():
    spec = PipelineSpec.model_validate(
        {
            "steps": [
                {"processor": "translate", "params": {"target": "en"}},
                {"processor": "summarize"},
            ],
            "exports": ["docx", "md"],
        }
    )

    assert [step.processor for step in spec.steps] == ["translate", "summarize"]
    assert spec.steps[0].params == {"target": "en"}
    assert spec.steps[1].params == {}
    assert spec.exports == ["docx", "md"]


def test_a_pipeline_must_name_its_exports():
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate({"steps": [{"processor": "enhance"}]})


EXPORTS = {"exports": ["vitepress"]}


@pytest.mark.parametrize(
    "spec",
    [
        {"steps": [{"processor": ""}], **EXPORTS},
        {"steps": [{"processor": "Translate!"}], **EXPORTS},
        {"steps": [{"processor": "enhance", "extra": 1}], **EXPORTS},
        {"steps": [{"processor": "enhance"}], "exports": []},
        {"steps": [{"processor": "enhance"}], "exports": ["md", "md"]},
        {"steps": [{"processor": "enhance"}] * 11, **EXPORTS},
        {"steps": [{"processor": "enhance"}], "unknown": True, **EXPORTS},
    ],
)
def test_invalid_pipeline_specs_are_rejected(spec):
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(spec)


class EchoParams(BaseModel):
    suffix: str = "!"


class MarkdownExtractor:
    name = "markdown"
    mime_types = frozenset({"text/markdown"})

    async def extract(self, data, options):
        text = data.read().decode()
        return Document(source=SOURCE, blocks=[Block(kind="paragraph", text=text)])


class EchoProcessor:
    name = "echo"
    params_model = EchoParams

    async def run(self, doc, params, ctx):
        reply = await ctx.llm.chat_completion([{"role": "user", "content": "hi"}])
        await ctx.emit({"status": "echo"})
        text = doc.to_markdown() + reply["choices"][0]["message"]["content"]
        return Artifact(
            document=doc.model_copy(
                update={"blocks": [Block(kind="paragraph", text=text)]}
            ),
            warnings=["echoed"],
        )


class MarkdownExporter:
    format = "md"
    media_type = "text/markdown"

    def export(self, artifact):
        return artifact.document.to_markdown().encode()


class FakeChat:
    async def chat_completion(self, messages, **kwargs):
        return {"choices": [{"message": {"content": "!"}}]}


def test_plugins_meet_the_ports_and_pass_an_artifact_along():
    events = []

    async def emit(event):
        events.append(event)

    async def run():
        doc = await MarkdownExtractor().extract(io.BytesIO(b"Hi"), ExtractOptions())
        ctx = RunContext(llm=FakeChat(), emit=emit)
        artifact = await EchoProcessor().run(doc, EchoParams(), ctx)
        return MarkdownExporter().export(artifact), artifact

    output, artifact = asyncio.run(run())

    assert isinstance(MarkdownExtractor(), Extractor)
    assert isinstance(EchoProcessor(), Processor)
    assert isinstance(MarkdownExporter(), Exporter)
    assert isinstance(FakeChat(), ChatModel)
    assert output == b"Hi!"
    assert artifact.warnings == ["echoed"]
    assert events == [{"status": "echo"}]


def test_a_run_context_ignores_progress_by_default():
    asyncio.run(RunContext(llm=FakeChat()).emit({"status": "x"}))


def test_a_pipeline_may_have_no_step():
    # Extract then export: today a format request without clean nor enhance.
    spec = PipelineSpec.model_validate({"steps": [], "exports": ["vitepress"]})

    assert spec.steps == []


class Suffix:
    name = "suffix"
    params_model = EchoParams

    async def run(self, doc, params, ctx):
        text = doc.to_markdown() + params.suffix
        return Artifact(
            document=doc.model_copy(
                update={"blocks": [Block(kind="paragraph", text=text)]}
            ),
            warnings=[f"added {params.suffix}"],
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            data={"last": params.suffix},
        )


def test_each_step_works_on_the_previous_document_and_reports_add_up():
    steps = [(Suffix(), EchoParams(suffix="!")), (Suffix(), EchoParams(suffix="?"))]

    artifact = asyncio.run(
        run_steps(
            steps,
            document(Block(kind="paragraph", text="Hi")),
            RunContext(llm=FakeChat()),
        )
    )

    assert artifact.document.to_markdown() == "Hi!?"
    assert artifact.warnings == ["added !", "added ?"]
    assert artifact.usage == {
        "prompt_tokens": 4,
        "completion_tokens": 2,
        "total_tokens": 6,
    }
    assert artifact.data == {"last": "?"}


def test_no_step_gives_back_the_document():
    doc = document(Block(kind="paragraph", text="Hi"))

    artifact = asyncio.run(run_steps([], doc, RunContext(llm=FakeChat())))

    assert artifact.document == doc
    assert artifact.usage == {}


class DataOnly:
    name = "data-only"
    params_model = EchoParams

    async def run(self, doc, params, ctx):
        return Artifact(data={"words": len(doc.to_markdown().split())})


def test_a_step_that_only_derives_data_may_be_the_last():
    steps = [(Suffix(), EchoParams(suffix=" there")), (DataOnly(), EchoParams())]
    doc = document(Block(kind="paragraph", text="Hi"))

    artifact = asyncio.run(run_steps(steps, doc, RunContext(llm=FakeChat())))

    assert artifact.document is None
    assert artifact.data == {"last": " there", "words": 2}


def test_no_step_may_follow_one_that_made_no_document():
    steps = [(DataOnly(), EchoParams()), (Suffix(), EchoParams())]
    doc = document(Block(kind="paragraph", text="Hi"))

    with pytest.raises(ValueError, match="no document"):
        asyncio.run(run_steps(steps, doc, RunContext(llm=FakeChat())))
