from pathlib import Path

import jinja2
import pytest

from src.services.prompts import load_prompt
from tests.conftest import FakeAIService


def md(content="# Title\n\n::: tip\nBody\n:::", name="doc.md"):
    return {"file": (name, content.encode(), "text/markdown")}


def test_enhancement_works_on_english_documents(client, ai):
    response = client.post("/format/doc?language=en", files=md())

    assert response.status_code == 200
    assert "language with code en" in ai.systems[0]
    assert "::: TIP TIP" in response.json()["formatted_content"]


def test_enhancement_defaults_to_french(client, ai):
    response = client.post(
        "/format/doc/text", json={"content": "::: tip\nCorps\n:::", "enhance": False}
    )

    assert "::: tip Conseil" in response.json()["formatted_content"]


def test_json_route_takes_the_language_too(client, ai):
    client.post("/format/doc/text", json={"content": "Body", "language": "en-GB"})

    assert "language with code en-GB" in ai.systems[0]


@pytest.mark.parametrize(
    "path", ["/format/doc?language=English", "/format/doc/stream?language=x"]
)
def test_invalid_language_gets_422(client, ai, path):
    assert client.post(path, files=md()).status_code == 422
    assert ai.prompts == []


def test_responses_name_the_prompt_version(client, ai):
    enhanced = client.post("/format/doc", files=md()).json()
    cleaned = client.post("/format/doc?enhance=false", files=md()).json()
    translated = client.post(
        "/translate-file",
        files=md(),
        data={"source_language": "fr", "target_language": "en"},
    ).json()

    assert enhanced["prompt"] == "enhance/v2"
    assert cleaned["prompt"] is None
    assert translated["prompt"] == "translate/v1"


def test_prompt_version_is_logged_with_the_usage(client, ai, caplog):
    caplog.set_level("INFO")

    client.post("/format/doc", files=md())

    [usage] = [r for r in caplog.records if hasattr(r, "prompt_tokens")]
    assert usage.prompt == "enhance/v2"


def test_a_missing_variable_fails_the_render():
    with pytest.raises(jinja2.UndefinedError):
        load_prompt("enhance", "v1").render(document="x")


def test_an_unknown_prompt_version_fails_at_load():
    with pytest.raises(jinja2.TemplateNotFound):
        load_prompt("enhance", "v999")


def test_no_prompt_text_is_left_in_python_modules():
    sources = "".join(p.read_text() for p in Path("src").rglob("*.py"))

    assert "Instructions" not in sources
    assert "You are" not in sources
    assert "Tu es" not in sources


class EchoingFenceAI(FakeAIService):
    """Echoes the <document> tags around its reply, as a real model did."""

    def __init__(self, wrap="<document>\n{}\n</document>"):
        super().__init__()
        self.wrap = wrap

    def reply(self, messages, model):
        response = super().reply(messages, model)
        message = response["choices"][0]["message"]
        message["content"] = self.wrap.format(message["content"])
        return response


@pytest.mark.parametrize(
    "wrap", ["<document>\n{}\n</document>", "<document>{}</document>"]
)
def test_echoed_document_tags_are_removed_from_the_enhanced_text(client, use_llm, wrap):
    use_llm(EchoingFenceAI(wrap))
    content = "---\ntitle: T\n---\n\n# Title\n\nBody"

    response = client.post(
        "/format/doc/text/markdown", json={"content": content, "clean": False}
    )

    # The frontmatter is back on the first line, where VitePress reads it.
    assert response.text == content.upper()


def test_echoed_document_tags_are_removed_from_translations(client, use_llm):
    use_llm(EchoingFenceAI())

    response = client.post(
        "/translate-file",
        files=md("# Titre\n\nCorps"),
        data={"source_language": "fr", "target_language": "en"},
    )

    assert response.json()["translated_content"] == "# TITRE\n\nCORPS"


def test_a_tag_inside_the_text_is_kept(client, use_llm):
    use_llm(EchoingFenceAI())

    response = client.post(
        "/format/doc/text/markdown",
        json={"content": "Use the <document> tag.", "clean": False},
    )

    assert response.text == "USE THE <DOCUMENT> TAG."


def test_a_document_that_starts_with_the_tag_keeps_it(client, ai):
    content = "<document>\nkept as written"

    response = client.post(
        "/format/doc/text/markdown", json={"content": content, "clean": False}
    )

    assert response.text == content.upper()
