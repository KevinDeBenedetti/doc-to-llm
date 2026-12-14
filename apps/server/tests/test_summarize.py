"""The `summarize` processor (#135): one call or map-reduce, cited points, JSON checked."""

import asyncio
import json

import pytest
from pydantic import ValidationError

from src.core.plugins import PLUGINS
from src.domain.document import Block, Document, SourceInfo
from src.domain.pipeline import run_steps
from src.domain.ports import RunContext
from src.services.runner import failure_of
from src.services.structured import InvalidReply
from tests.conftest import FakeAIService

SHA = "0" * 64
MARKDOWN = SourceInfo(filename="guide.md", mime="text/markdown", sha256=SHA, size=1)
PDF = SourceInfo(
    filename="report.pdf", mime="application/pdf", sha256=SHA, size=1, pages=3
)

SHORT = Document(
    source=MARKDOWN,
    blocks=[
        Block(kind="heading", level=1, text="Guide"),
        Block(kind="paragraph", text="Install the tool with make."),
        Block(kind="heading", level=2, text="Usage"),
        Block(kind="paragraph", text="Run it on a document."),
    ],
)


def long_document(sections=3):
    blocks = []
    for number in range(1, sections + 1):
        blocks.append(Block(kind="heading", level=2, text=f"Part {number}"))
        blocks += [
            Block(kind="paragraph", text=f"Sentence {i} of part {number}. " * 20)
            for i in range(5)
        ]
    return Document(source=MARKDOWN, blocks=blocks)


def reply(summary="A summary.", points=()):
    return json.dumps({"summary": summary, "points": list(points)})


class ScriptedLLM:
    """Answers each call with the next scripted reply, or `answer(user)`."""

    def __init__(self, *replies, answer=None):
        self.replies = list(replies)
        self.answer = answer
        self.calls = []

    async def chat_completion(self, messages, model=None, **kwargs):
        self.calls.append(messages)
        await asyncio.sleep(0)
        user = messages[1]["content"]
        content = self.replies.pop(0) if self.replies else self.answer(user)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        }


def step(name, **params):
    processor = PLUGINS.processor(name)
    return processor, processor.params_model(**params)


def summarize(doc, llm, **params):
    processor, checked = step("summarize", **params)
    return asyncio.run(processor.run(doc, checked, RunContext(llm=llm)))


def test_a_short_document_is_summarized_in_one_call_citing_its_sections():
    point = {"text": "Install with make.", "pages": [], "sections": ["Guide"]}
    llm = ScriptedLLM(reply("The guide installs and runs the tool.", [point]))

    artifact = summarize(SHORT, llm, style="key_points")

    assert len(llm.calls) == 1
    assert artifact.data["summary"] == {
        "summary": "The guide installs and runs the tool.",
        "points": [point],
    }
    markdown = artifact.document.to_markdown()
    assert markdown.startswith("The guide installs and runs the tool.")
    assert "- Install with make. (§ Guide)" in markdown
    assert artifact.usage == {
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
    }
    assert artifact.warnings == []
    assert artifact.data["prompt"] == "summarize/v1"
    # The model is told which sections it may cite.
    assert "Guide" in llm.calls[0][1]["content"]
    assert "Usage" in llm.calls[0][1]["content"]


def test_a_long_document_makes_one_call_per_chunk_then_one_merge():
    def answer(user):
        if "Merge" in user:
            return reply("Whole.", [{"text": "All parts.", "sections": ["Part 2"]}])
        part = next(n for n in (1, 2, 3) if f"Part {n}" in user)
        return reply(f"Part {part}.", [{"text": "p", "sections": [f"Part {part}"]}])

    llm = ScriptedLLM(answer=answer)

    artifact = summarize(long_document(), llm, style="key_points")

    merges = [call for call in llm.calls if "Merge" in call[1]["content"]]
    assert len(merges) == 1
    assert len(llm.calls) == 4  # three parts of 2,500+ characters, then the merge
    # The merge reads every partial summary.
    assert all(f"Part {n}." in merges[0][1]["content"] for n in (1, 2, 3))
    assert artifact.data["summary"]["summary"] == "Whole."
    assert artifact.usage["total_tokens"] == 4 * 14


def test_points_cite_the_pages_of_a_paged_source():
    doc = Document(
        source=PDF,
        blocks=[
            Block(kind="heading", level=1, text="Report", page=1),
            Block(kind="paragraph", text="Sales rose.", page=2),
            Block(kind="paragraph", text="Costs fell.", page=3),
        ],
    )
    point = {"text": "Sales rose.", "pages": [2], "sections": ["Report"]}
    llm = ScriptedLLM(reply("Better year.", [point]))

    artifact = summarize(doc, llm, style="key_points")

    assert artifact.data["summary"]["points"] == [point]
    assert "Pages: 1, 2, 3" in llm.calls[0][1]["content"]
    assert "(p. 2; § Report)" in artifact.document.to_markdown()


def test_a_citation_the_source_does_not_have_is_dropped_with_a_warning():
    point = {"text": "x", "pages": [7], "sections": ["Guide", "Nowhere"]}
    llm = ScriptedLLM(reply("S.", [point]))

    artifact = summarize(SHORT, llm, style="key_points")

    assert artifact.data["summary"]["points"] == [
        {"text": "x", "pages": [], "sections": ["Guide"]}
    ]
    assert artifact.warnings == [
        "Summary point 1 cites page 7, which the source does not have: dropped",
        "Summary point 1 cites section 'Nowhere', which the source does not have: "
        "dropped",
    ]


def test_a_point_citing_nothing_is_kept_with_a_warning():
    llm = ScriptedLLM(reply("S.", [{"text": "x", "sections": ["Nowhere"]}]))

    artifact = summarize(SHORT, llm, style="key_points")

    assert artifact.data["summary"]["points"] == [
        {"text": "x", "pages": [], "sections": []}
    ]
    assert artifact.warnings[-1] == "Summary point 1 cites nothing in the source"


def test_a_tldr_has_no_points_and_a_shorter_default_length():
    llm = ScriptedLLM(reply("Short.", [{"text": "extra", "sections": ["Guide"]}]))

    artifact = summarize(SHORT, llm, style="tldr")

    assert artifact.data["summary"] == {"summary": "Short.", "points": []}
    assert "at most 60 words" in llm.calls[0][1]["content"]


def test_an_invalid_reply_is_asked_again_once():
    llm = ScriptedLLM("not json", "```json\n" + reply("Fixed.") + "\n```")

    artifact = summarize(SHORT, llm, style="tldr")

    assert artifact.data["summary"]["summary"] == "Fixed."
    assert len(llm.calls) == 2
    # The second ask shows the model its reply and what was wrong with it.
    assert llm.calls[1][2] == {"role": "assistant", "content": "not json"}
    assert "JSON" in llm.calls[1][3]["content"]
    assert artifact.usage["total_tokens"] == 2 * 14


def test_a_json_object_with_text_around_it_is_read():
    llm = ScriptedLLM("Here it is:\n```json\n" + reply("Found.") + "```")

    artifact = summarize(SHORT, llm, style="tldr")

    assert artifact.data["summary"]["summary"] == "Found."
    assert len(llm.calls) == 1


def test_the_models_text_reads_as_written_in_the_markdown():
    point = {"text": "first\n- second", "sections": ["Guide"]}
    llm = ScriptedLLM(reply("# Not a heading", [point]))

    blocks = summarize(SHORT, llm, style="key_points").document.blocks

    assert [block.kind for block in blocks] == ["paragraph", "list"]
    # One line: the dash inside it is no list marker.
    assert blocks[1].to_markdown() == "- first - second (§ Guide)"
    assert blocks[0].to_markdown() == "\\# Not a heading"


def test_a_heading_inside_code_is_not_a_section_to_cite():
    filler = "Words here. " * 230
    doc = Document(
        source=MARKDOWN,
        blocks=[
            Block(kind="heading", level=1, text="Intro"),
            Block(kind="paragraph", text=filler),
            Block(kind="code", text="## Install"),
            Block(kind="heading", level=1, text="Usage"),
            Block(kind="paragraph", text=filler),
            Block(kind="heading", level=2, text="Install"),
            Block(kind="paragraph", text=filler),
        ],
    )
    llm = ScriptedLLM(answer=lambda user: reply("S."))

    summarize(doc, llm, style="tldr")

    first = llm.calls[0][1]["content"]
    assert 'Sections: ["Intro"]' in first


def test_a_reply_invalid_twice_fails_the_step():
    llm = ScriptedLLM('{"summary": 3}', "still not json")

    with pytest.raises(InvalidReply):
        summarize(SHORT, llm, style="tldr")

    failure = failure_of(InvalidReply("summarize/v1"))
    assert failure.code == "invalid_llm_reply"


def test_a_failed_chunk_fails_the_step():
    def answer(user):
        if "Part 2" in user:
            raise RuntimeError("provider down")
        return reply("Part.")

    with pytest.raises(RuntimeError):
        summarize(long_document(), ScriptedLLM(answer=answer), style="tldr")


def test_translate_then_summarize_summarizes_the_translation():
    class Both(FakeAIService):
        def reply(self, messages, model):
            if "JSON" not in messages[0]["content"]:
                return super().reply(messages, model)
            self.prompts.append(messages[1]["content"])
            return {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": reply("S.")}}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    llm = Both()
    steps = [
        step("translate", source_language="en", target_language="fr"),
        step("summarize", style="tldr", language="fr"),
    ]

    artifact = asyncio.run(run_steps(steps, SHORT, RunContext(llm=llm)))

    # The fake translates by upper-casing: the summary is asked of that text.
    assert "INSTALL THE TOOL WITH MAKE." in llm.prompts[-1]
    assert artifact.data["summary"]["summary"] == "S."


def test_the_estimate_counts_every_call_and_the_asking_again():
    processor, params = step("summarize", style="tldr")

    one_call = processor.estimate_tokens(SHORT, params)
    map_reduce = processor.estimate_tokens(long_document(), params)

    # A single call: prompt and reply budget (1000 tokens of headroom at
    # least), twice for the asking again.
    assert one_call > 2 * 1000
    # Three map calls and a merge, each asked twice at most.
    assert map_reduce > 4 * 2 * 1000


def test_params_are_checked():
    with pytest.raises(ValidationError):
        step("summarize", style="poem")
    with pytest.raises(ValidationError):
        step("summarize", style="tldr", language="English")
    with pytest.raises(ValidationError):
        step("summarize", style="tldr", max_words=5)
