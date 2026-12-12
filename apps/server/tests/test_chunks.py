import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.domain.document import Block
from src.markdown import chunking
from src.markdown.chunking import rewrite_chunks, split_into_chunks


def section(i, code_lines=3):
    code = "\n".join(f"print({i}, {n})" for n in range(code_lines))
    return f"## Section {i}\n\n" + "Texte. " * 80 + f"\n\n```python\n{code}\n```"


def fences(chunk):
    return sum(1 for line in chunk.split("\n") if line.lstrip().startswith("```"))


def test_the_issue_document_is_cut_at_headings_with_balanced_fences():
    # Six `## Section` blocks each ending in a small fenced block (#41).
    content = "\n\n".join(section(i) for i in range(6))

    chunks = split_into_chunks(content)

    assert len(chunks) > 1
    assert all(chunk.startswith("## Section") for chunk in chunks)
    assert all(fences(chunk) % 2 == 0 for chunk in chunks)


def test_joining_the_chunks_gives_back_the_document():
    content = "\n\n".join(section(i) for i in range(6)) + "\n\n\nFin\n"

    assert "\n\n".join(split_into_chunks(content)) == content


def test_fenced_code_longer_than_a_chunk_stays_whole():
    code = "\n\n".join(f"line {n} " + "x" * 40 for n in range(10))
    content = f"# Code\n\nIntro\n\n```text\n{code}\n```\n\nAfter"

    chunks = split_into_chunks(content, max_chars=200)

    [code_chunk] = [c for c in chunks if "```" in c]
    assert fences(code_chunk) == 2
    assert code in code_chunk
    assert "\n\n".join(chunks) == content


def test_a_long_section_is_cut_at_paragraphs():
    content = "## Long\n\n" + "\n\n".join(
        f"Paragraph {n} " + "y" * 50 for n in range(5)
    )

    chunks = split_into_chunks(content, max_chars=100)

    assert len(chunks) == 5
    assert all(len(chunk) <= 100 for chunk in chunks)


def test_small_sections_share_a_chunk():
    content = "# A\n\nun\n\n## B\n\ndeux\n\n## C\n\ntrois"

    assert split_into_chunks(content) == [content]


def test_empty_document_has_no_chunk():
    assert split_into_chunks("") == []


LINES = st.lists(
    st.one_of(
        st.sampled_from(["", "", "# T", "## S", "```", "~~~", "x" * 70]),
        st.text(alphabet="ab \n", max_size=30),
    ),
    max_size=80,
)


@given(LINES)
def test_any_document_round_trips_and_no_chunk_cuts_a_fence(lines):
    content = "\n".join(lines)

    chunks = split_into_chunks(content)

    assert "\n\n".join(chunks) == content or (not chunks and not content.strip())
    assert all(chunk.strip() for chunk in chunks)
    # A cut never falls inside a fence: only an unclosed one, last, is odd.
    assert all(fences(chunk) % 2 == 0 for chunk in chunks[:-1])


def test_a_shorter_or_different_fence_inside_a_block_does_not_close_it():
    # The ``` line opens nothing inside a ~~~ block: only ~~~ closes it.
    block = "~~~md\nExample:\n```js\n\n## Not a heading\n\n" + "z" * 40 + "\n~~~"
    content = "# Doc\n\n" + "w" * 50 + "\n\n" + block + "\n\nEnd"

    chunks = split_into_chunks(content, max_chars=60)

    assert any(block in chunk for chunk in chunks)
    assert "\n\n".join(chunks) == content


def test_four_backtick_fence_holds_a_three_backtick_example():
    block = "````md\n```\n\n## inside\n\n" + "u" * 30 + "\n````"
    content = "Intro " + "v" * 40 + "\n\n" + block

    assert any(block in chunk for chunk in split_into_chunks(content, max_chars=40))


def crlf_sections():
    return "\r\n\r\n".join(f"## S{i}\r\n\r\n" + "t" * 2000 for i in range(10))


def test_crlf_upload_is_split_like_lf(client, ai):
    files = {"file": ("doc.md", crlf_sections().encode(), "text/markdown")}

    client.post("/format/doc?clean=false", files=files)

    assert len(ai.chunks) == 10


def test_crlf_json_content_is_split_like_lf(client, ai):
    client.post("/format/doc/text", json={"content": crlf_sections(), "clean": False})

    assert len(ai.chunks) == 10


def test_the_reply_budget_of_a_full_chunk_is_pinned():
    # 3,000 characters at 3 characters per token, plus the headroom (#101).
    assert chunking.reply_budget("x" * 3000) == 2000


def test_a_fenced_block_longer_than_a_chunk_gets_a_bigger_budget():
    # Such a block is never cut, so a fixed cap would truncate its reply.
    assert chunking.reply_budget("x" * 12000) == 5000


def test_the_budget_rounds_partial_tokens_up():
    assert chunking.reply_budget("x") == 1 + chunking.REPLY_HEADROOM


def test_a_rewrite_chunk_carries_its_pages_and_heading_path():
    blocks = [
        Block(kind="heading", text="Guide", level=1, markdown="# Guide", page=1),
        Block(kind="paragraph", text="Intro.", markdown="Intro.", page=1),
        Block(kind="heading", text="Install", level=2, markdown="## Install", page=2),
        Block(kind="paragraph", text="x" * 50, markdown="x" * 50, page=3),
    ]

    chunks = rewrite_chunks(blocks, 40)

    assert [(c.text, c.pages, c.headings) for c in chunks] == [
        # The short section packs with the next heading, as the text cutter does.
        ("# Guide\n\nIntro.\n\n## Install", (1, 2), ("Guide",)),
        ("x" * 50, (3,), ("Guide", "Install")),
    ]


# A prefix, then one character repeated, then an end that is never it.
HOSTILE_LINES = {
    "heading_spaces": ("# a", " "),
    "heading_hashes": ("# a", "#"),
    "indented": ("", " "),
    "list_digits": ("", "0"),
}


@pytest.mark.parametrize("name", sorted(HOSTILE_LINES))
def test_a_hostile_line_is_cut_in_linear_time(name):
    prefix, repeated = HOSTILE_LINES[name]
    # A regex holds the GIL: only a child process can be stopped on time.
    script = (
        "from src.markdown.chunking import split_into_chunks\n"
        f"split_into_chunks({prefix!r} + {repeated!r} * 200_000 + 'x')\n"
    )
    subprocess.run(  # noqa: S603 - a fixed command, constants only
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=20,
    )
