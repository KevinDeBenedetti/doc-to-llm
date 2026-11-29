"""Properties of the formatter that must hold for any Markdown input."""

from hypothesis import given
from hypothesis import strategies as st

from src.services.vitepress import (
    format_vitepress_markdown,
    split_frontmatter,
)

LINES = st.lists(
    st.one_of(
        st.text(alphabet=st.characters(exclude_characters="\n\r"), max_size=40),
        st.sampled_from(
            [
                "# Titre",
                "::: tip",
                ":::",
                "[page](guide/intro)",
                "![img](a.png)",
                "[ext](https://example.com/x)",
                "```",
            ]
        ),
    ),
    max_size=30,
)


@given(LINES)
def test_formatting_is_idempotent(lines):
    once = format_vitepress_markdown("\n".join(lines))

    assert format_vitepress_markdown(once) == once


@given(LINES, st.text(alphabet=st.characters(exclude_characters="`~\n\r"), max_size=60))
def test_fenced_code_is_never_modified(lines, code):
    code_block = ["```", "[page](guide/intro)", "::: tip", code, "```"]
    document = "\n".join(["# Titre", *code_block, *lines])

    formatted = format_vitepress_markdown(document).split("\n")

    assert formatted[1:6] == code_block


@given(
    st.dictionaries(
        st.from_regex(r"[a-zA-Z][a-zA-Z0-9_]{0,10}", fullmatch=True),
        st.from_regex(r"[a-z0-9 ]{1,10}", fullmatch=True),
        max_size=5,
    ),
    LINES,
)
def test_frontmatter_keys_are_preserved(keys, body):
    frontmatter = [f"{key}: {value}" for key, value in keys.items()]
    document = "\n".join(["---", *frontmatter, "---", *body])

    formatted, _ = split_frontmatter(format_vitepress_markdown(document).split("\n"))

    assert formatted is not None
    assert formatted[: len(frontmatter)] == frontmatter
