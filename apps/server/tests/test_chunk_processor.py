"""The `chunk` processor: chunks cut by structure, never inside code or a table (#134)."""

import asyncio

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from evals.chunks import fence_lines
from evals.run import FENCE
from src.core.plugins import PLUGINS
from src.domain.document import Block, Document, SourceInfo
from src.domain.pipeline import PipelineSpec, Step, run_steps
from src.domain.ports import RunContext
from src.extractors.markdown import markdown_document
from src.markdown.chunking import chunk_document
from src.processors.chunk import ChunkParams
from tests.conftest import FakeAIService

SOURCE = SourceInfo(filename="guide.md", mime="text/markdown", sha256="0" * 64, size=0)
# Ten sentences of 21 characters, one space apart: 219 characters.
SENTENCES = " ".join(f"Sentence {n} ends here." for n in range(10))


def chunks_of(markdown, max_chars=3000):
    chunks, _ = chunk_document(markdown_document(markdown, SOURCE), max_chars)
    return chunks


def texts(markdown, max_chars=3000):
    return [chunk["text"] for chunk in chunks_of(markdown, max_chars)]


def test_each_section_starts_a_chunk():
    chunks = chunks_of(
        "# Guide\n\nIntro.\n\n## Install\n\nRun it.\n\n## Use\n\nCall it."
    )

    assert [chunk["text"] for chunk in chunks] == [
        "# Guide\n\nIntro.",
        "## Install\n\nRun it.",
        "## Use\n\nCall it.",
    ]
    # Markdown has no pages.
    assert [chunk["pages"] for chunk in chunks] == [[], [], []]


def test_headings_with_nothing_between_them_share_a_chunk():
    assert texts("# Guide\n\n## Install\n\nRun it.") == [
        "# Guide\n\n## Install\n\nRun it."
    ]


def test_a_chunk_reports_its_size_and_estimated_tokens():
    [chunk] = chunks_of("# Guide\n\nIntro.")

    assert chunk == {
        "index": 0,
        "text": "# Guide\n\nIntro.",
        "chars": 15,
        "tokens_estimate": 5,
        "headings": ["Guide"],
        "pages": [],
    }


def test_a_section_over_max_chars_is_cut_between_its_blocks():
    first, second = "a" * 60, "b" * 60

    assert texts(f"## Long\n\n{first}\n\n{second}", max_chars=100) == [
        f"## Long\n\n{first}",
        second,
    ]


def test_each_chunk_names_the_headings_of_its_section():
    markdown = "\n\n".join(
        [
            "# Guide",
            "## Install",
            "### Linux",
            "Run the script.",
            "## Use",
            "Call the API.",
            "b" * 80,
            "c" * 80,
        ]
    )

    chunks = chunks_of(markdown, max_chars=100)

    assert [(chunk["text"], chunk["headings"]) for chunk in chunks] == [
        (
            "# Guide\n\n## Install\n\n### Linux\n\nRun the script.",
            ["Guide", "Install", "Linux"],
        ),
        ("## Use\n\nCall the API.", ["Guide", "Use"]),
        # Chunks that start inside a section still name it.
        ("b" * 80, ["Guide", "Use"]),
        ("c" * 80, ["Guide", "Use"]),
    ]


def test_each_chunk_lists_the_pages_its_blocks_came_from():
    blocks = [
        Block(kind="heading", text="Report", level=1, page=1),
        Block(kind="paragraph", text="a" * 60, page=1),
        Block(kind="paragraph", text="b" * 60, page=2),
        Block(kind="paragraph", text="c" * 30, page=3),
    ]

    chunks, _ = chunk_document(Document(source=SOURCE, blocks=blocks), 100)

    assert [chunk["pages"] for chunk in chunks] == [[1], [2, 3]]


CODE = "\n".join(["```python", *["print('x')"] * 30, "```"])
TABLE = "\n".join(["| a | b |", "|---|---|", *["| x | y |"] * 30])


@pytest.mark.parametrize(("block", "chars"), [(CODE, 343), (TABLE, 319)])
def test_a_code_block_or_table_over_max_chars_stays_whole_with_a_warning(block, chars):
    doc = markdown_document(f"Before.\n\n{block}\n\nAfter.", SOURCE)

    chunks, warnings = chunk_document(doc, 100)

    assert [chunk["text"] for chunk in chunks] == ["Before.", block, "After."]
    assert chunks[1]["chars"] == chars
    assert warnings == [
        f"Chunk 1 has {chars} characters, over max_chars (100): "
        "fenced code and tables are never cut"
    ]


def test_a_long_paragraph_is_cut_at_sentence_ends():
    chunks = texts(SENTENCES, max_chars=100)

    assert chunks == [
        "Sentence 0 ends here. Sentence 1 ends here. "
        "Sentence 2 ends here. Sentence 3 ends here.",
        "Sentence 4 ends here. Sentence 5 ends here. "
        "Sentence 6 ends here. Sentence 7 ends here.",
        "Sentence 8 ends here. Sentence 9 ends here.",
    ]


def test_a_heading_keeps_the_start_of_a_long_paragraph():
    chunks = texts(f"## Title\n\n{SENTENCES}", max_chars=100)

    assert chunks[0] == (
        "## Title\n\nSentence 0 ends here. Sentence 1 ends here. "
        "Sentence 2 ends here. Sentence 3 ends here."
    )
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert " ".join(chunks[1:]) == SENTENCES.split("Sentence 3 ends here. ")[1]


def test_text_without_sentence_ends_is_cut_at_spaces_then_anywhere():
    words = " ".join(["word"] * 50)

    assert all(len(chunk) <= 100 for chunk in texts(words, 100))
    assert " ".join(texts(words, 100)) == words
    assert texts("x" * 250, 100) == ["x" * 100, "x" * 100, "x" * 50]


def test_sentences_of_a_language_without_spaces_are_cut_at_their_ends():
    sentence = "これは文です。"  # 7 characters, no space after its end

    chunks = texts(sentence * 30, max_chars=50)

    assert chunks[0] == sentence * 7
    assert "".join(chunks) == sentence * 30


def test_a_list_is_cut_between_its_items():
    items = [f"- Item {n} of the list, with some text" for n in range(10)]

    chunks = texts("\n".join(items), max_chars=100)

    assert len(chunks) > 1
    assert [line for chunk in chunks for line in chunk.split("\n")] == items


def test_fenced_code_inside_a_list_is_never_cut():
    code = "\n".join(["  ```sh", "  make setup", "", "  make test", "  ```"])
    markdown = (
        f"- Install:\n{code}\n- Then run the app with the command below and wait."
    )

    chunks = texts(markdown, max_chars=40)

    assert code in chunks
    assert all(fence_lines(chunk) % 2 == 0 for chunk in chunks)


def test_fenced_code_under_a_nested_list_item_is_never_cut():
    # Indented 4 spaces, with a blank line inside: the Markdown extractor
    # (fences of 0 to 3 spaces) cuts it into two blocks.
    steps = "\n".join(f"    make step{n}" for n in range(8))
    code = f"    ```sh\n{steps}\n\n    make done\n    ```"

    chunks = texts(f"- a\n  - b\n{code}\n\nAfter.", max_chars=100)

    assert all(fence_lines(chunk) % 2 == 0 for chunk in chunks)
    assert any(code in chunk for chunk in chunks)


def test_the_document_passes_through_and_later_steps_keep_the_chunks():
    doc = markdown_document("# Guide\n\nSome text.", SOURCE)
    ctx = RunContext(llm=FakeAIService())

    chunked = asyncio.run(PLUGINS.processor("chunk").run(doc, ChunkParams(), ctx))
    spec = PipelineSpec(
        steps=[Step(processor="chunk"), Step(processor="vitepress-format")],
        exports=["vitepress"],
    )
    artifact = asyncio.run(run_steps(PLUGINS.resolve(spec), doc, ctx))

    assert chunked.document == doc
    assert [chunk["text"] for chunk in artifact.data["chunks"]] == [
        "# Guide\n\nSome text."
    ]


@pytest.mark.parametrize(
    "params", [{"max_chars": 99}, {"max_chars": 100_001}, {"max_char": 500}]
)
def test_a_size_out_of_bounds_or_an_unknown_param_is_refused(params):
    spec = PipelineSpec(
        steps=[Step(processor="chunk", params=params)], exports=["vitepress"]
    )

    with pytest.raises(ValidationError):
        PLUGINS.resolve(spec)


# Documents built from parts that make chunking hard: fenced code inside a
# list or a paragraph, headings with a body, text without a sentence end or a
# space, tables, blank lines inside code. Parts joined by a single line break
# merge into one block.

WORD = st.text(alphabet="abcdefghij", min_size=1, max_size=12)
PROSE = st.one_of(
    st.lists(st.lists(WORD, min_size=1, max_size=10), min_size=1, max_size=8).map(
        lambda sentences: " ".join(" ".join(words) + "." for words in sentences)
    ),
    st.lists(WORD, min_size=1, max_size=60).map(" ".join),
    st.text(alphabet="xyz", min_size=1, max_size=300),
    st.lists(st.sampled_from(["文字", "です", "。"]), min_size=1, max_size=80).map(
        "".join
    ),
)
CODE_PART = st.lists(st.text(alphabet="abc ()=", max_size=30), max_size=12).map(
    lambda lines: "\n".join(["```", *lines, "```"])
)
PARTS = st.one_of(
    st.builds(lambda level, title: f"{'#' * level} {title}", st.integers(1, 6), WORD),
    st.lists(PROSE, min_size=1, max_size=3).map("\n".join),
    st.lists(PROSE, min_size=1, max_size=6).map(
        lambda items: "\n".join(f"- {item}" for item in items)
    ),
    CODE_PART,
    st.lists(st.text(alphabet="abc ", max_size=10), min_size=1, max_size=10).map(
        lambda cells: "\n".join(["| h |", "|---|", *(f"| {cell} |" for cell in cells)])
    ),
    # Fenced code under a list item, or under a nested one (4 spaces).
    st.builds(
        lambda item, indent, code: f"- {item}\n"
        + "\n".join(f"{indent}{line}" if line else "" for line in code.split("\n")),
        PROSE,
        st.sampled_from(["  ", "    "]),
        CODE_PART,
    ),
)


def one_code_block_or_table(text):
    lines = [line for line in text.split("\n") if line.strip()]
    fenced = len(lines) >= 2 and all(
        FENCE.match(line) for line in (lines[0], lines[-1])
    )
    return fenced or all(line.lstrip().startswith("|") for line in lines)


@given(
    st.lists(
        st.tuples(PARTS, st.sampled_from(["\n\n", "\n"])), min_size=1, max_size=10
    ),
    st.integers(min_value=20, max_value=300),
    st.integers(min_value=0, max_value=10),
)
def test_only_one_code_block_or_table_passes_max_chars(parts, max_chars, blank_at):
    markdown = "".join(part + separator for part, separator in parts)
    blocks = markdown_document(markdown, SOURCE).blocks
    # A block of whitespace, as an extractor can leave one.
    blocks.insert(min(blank_at, len(blocks)), Block(kind="paragraph", text="   "))
    doc = Document(source=SOURCE, blocks=blocks)

    chunks, warnings = chunk_document(doc, max_chars)

    # Nothing lost, nothing added, in order: only whitespace at a cut changes.
    assert "".join("".join(chunk["text"].split()) for chunk in chunks) == "".join(
        doc.to_markdown().split()
    )
    oversized = [chunk for chunk in chunks if chunk["chars"] > max_chars]
    assert all(one_code_block_or_table(chunk["text"]) for chunk in oversized)
    assert len(warnings) == len(oversized)
    assert all(fence_lines(chunk["text"]) % 2 == 0 for chunk in chunks)
    assert all(chunk["chars"] == len(chunk["text"]) for chunk in chunks)
    assert [chunk["index"] for chunk in chunks] == list(range(len(chunks)))
