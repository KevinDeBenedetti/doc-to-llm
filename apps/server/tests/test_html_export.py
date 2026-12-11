"""The `html` export (#139): a preview in which model output never runs a script."""

import asyncio
from html.parser import HTMLParser

import pytest

from src.core.plugins import PLUGINS
from src.domain.ports import Artifact, RunContext
from src.extractors.markdown import markdown_document
from tests.conftest import FakeAIService
from tests.test_exporters import GOLDEN, SOURCE, every_kind

HOSTILE = (
    "# Title\n\n"
    "<script>alert(1)</script>\n\n"
    '<img src="x" onerror="alert(2)">\n\n'
    "[click](javascript:alert(3)) and [ok](https://example.com)\n\n"
    '![pic](x" onerror="alert(4))\n\n'
    '<a href="javascript:alert(5)">raw</a>\n\n'
    "[enc](JaVaScRiPt&#58;alert(6))\n\n"
    "[data](data:text/html;base64,PHNjcmlwdD4=) [vb](vbscript:msgbox(7))\n\n"
    "![pixel](https://tracker.example/p.gif?leak=1)"
)


class Elements(HTMLParser):
    """Every element of a page, with its attributes."""

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


def elements(html):
    parser = Elements()
    parser.feed(html)
    return parser.found


def export_html(doc):
    return PLUGINS.exporter("html").export(Artifact(document=doc)).decode()


def test_the_html_of_the_shared_document_matches_its_golden_file():
    html = PLUGINS.exporter("html").export(Artifact(document=every_kind()))

    assert html == (GOLDEN / "every_kind.html").read_bytes()


def test_the_page_forbids_scripts():
    html = export_html(every_kind())

    policy = next(
        attrs["content"]
        for tag, attrs in elements(html)
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy"
    )
    assert "default-src 'none'" in policy
    assert "script-src" not in policy
    assert "img-src" not in policy


def test_an_image_is_shown_as_its_text_and_alignment_is_kept():
    doc = markdown_document(
        "![A diagram](diagram.png)\n\n| a | b |\n|:-:|--:|\n| 1 | 2 |", SOURCE
    )

    html = export_html(doc)

    assert "<p>[Image: A diagram]</p>" in html
    assert '<td style="text-align:center">1</td>' in html


class Hostile(FakeAIService):
    """A model whose every reply is the hostile Markdown."""

    def reply(self, messages, model):
        response = super().reply(messages, model)
        response["choices"][0]["message"]["content"] = HOSTILE
        return response


def test_model_output_can_run_no_script():
    translate = PLUGINS.processor("translate")
    step = translate.params_model(source_language="en", target_language="fr")
    artifact = asyncio.run(
        translate.run(
            markdown_document("Some text.", SOURCE), step, RunContext(llm=Hostile())
        )
    )

    html = PLUGINS.exporter("html").export(artifact).decode()

    found = elements(html)
    assert "script" not in [tag for tag, _ in found]
    for tag, attrs in found:
        assert not [name for name in attrs if name.startswith("on")], (tag, attrs)
        for name in ("href", "src"):
            value = (attrs.get(name) or "").strip().lower()
            assert not value.startswith(("javascript", "data", "vbscript")), (
                tag,
                attrs,
            )
    # Nothing is fetched: the image is its alternative text.
    assert "img" not in [tag for tag, _ in found]
    assert "tracker.example" not in html
    # The safe link stays, with its rel.
    assert ("a", {"href": "https://example.com", "rel": "noopener noreferrer"}) in found


@pytest.mark.parametrize("title", ["</title><script>alert(1)</script>", "A & B <i>"])
def test_the_title_is_escaped(title):
    doc = markdown_document("Text.", SOURCE).model_copy(
        update={"metadata": {"title": title}}
    )

    html = export_html(doc)

    assert "<script" not in html
    assert "<i>" not in html
