"""HTML extraction (#127): a saved web page's main content as blocks."""

import asyncio
import io
import socket
from pathlib import Path

import pytest

from src.domain.ports import ExtractionError, ExtractOptions
from src.extractors.html import HtmlExtractor

PAGE = (Path(__file__).parent / "fixtures" / "page.html").read_bytes()


def extract(data, filename="page.html"):
    return asyncio.run(
        HtmlExtractor().extract(io.BytesIO(data), ExtractOptions(filename=filename))
    )


def test_a_page_gives_its_main_content_without_menu_footer_or_script():
    doc = extract(PAGE)

    assert [(b.kind, b.level) for b in doc.blocks] == [
        ("heading", 1),
        ("paragraph", None),
        ("paragraph", None),
        ("heading", 2),
        ("list", None),
        ("heading", 2),
        ("table", None),
        ("paragraph", None),
    ]
    markdown = doc.to_markdown()
    assert "- Two new offices\n- Twelve hires" in markdown
    assert "| North | 120 |" in markdown
    for left_out in (
        "Home",
        "About",
        "Copyright",
        "tracker",
        "sponsor",
        "analytics-beacon",
    ):
        assert left_out not in markdown
    assert doc.source.mime == "text/html"


def test_a_page_gives_its_title_author_and_date():
    doc = extract(PAGE)

    assert doc.metadata == {
        "title": "Annual report",
        "author": "Finance team",
        "date": "2026-01-31",
    }


def test_markup_written_as_text_stays_text():
    markdown = extract(PAGE).to_markdown()

    assert "\\<b>tags\\</b>" in markdown


def test_no_line_ends_with_a_space():
    assert all(
        line == line.rstrip() for line in extract(PAGE).to_markdown().split("\n")
    )


def test_a_page_with_no_main_content_gives_no_blocks():
    doc = extract(
        b"<!doctype html><html><body><script>var x = 1;</script></body></html>"
    )

    assert doc.blocks == []


def test_no_url_is_fetched(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    page = PAGE.replace(
        b"<article>",
        b'<article><img src="https://example.com/a.png"><iframe src="https://example.com/"></iframe>',
    )

    assert extract(page).blocks


def test_text_that_is_not_utf8_is_refused():
    with pytest.raises(ExtractionError, match="UTF-8"):
        extract(b"<html><body>\xff\xfe</body></html>")


def page(body, footer=""):
    return f"<!doctype html><html><head><title>T</title></head><body><article>{body}</article>{footer}</body></html>".encode()


LONG = "Sales grew in every region this year, with two new offices opened."


def test_a_code_block_does_not_swallow_the_next_paragraph():
    doc = extract(
        page(
            f"<p>{LONG}</p><pre><code>def f():\n    return 1</code></pre><p>{LONG}</p>"
        )
    )

    assert [b.kind for b in doc.blocks] == ["paragraph", "code", "paragraph"]


def test_a_table_without_a_header_row_is_still_a_table():
    doc = extract(
        page(
            f"<p>{LONG}</p><table><tr><td>North</td><td>120</td></tr><tr><td>South</td><td>95</td></tr></table>"
        )
    )

    assert doc.blocks[1].markdown == "| North | 120 |\n|---|---|\n| South | 95 |"


def test_no_date_is_guessed_from_a_copyright_line():
    doc = extract(page(f"<p>{LONG}</p>", "<footer>Copyright 2026 Example</footer>"))

    assert "date" not in doc.metadata


def test_a_pipe_in_a_cell_adds_no_column():
    doc = extract(
        page(
            f"<p>{LONG}</p><table><tr><td>a | b</td><td>1</td></tr><tr><td>c</td><td>2</td></tr></table>"
        )
    )

    assert doc.blocks[1].markdown.split("\n")[1] == "|---|---|"
