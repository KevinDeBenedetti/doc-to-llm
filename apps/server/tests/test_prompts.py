from pathlib import Path

import jinja2
import pytest

from src.services.prompts import load_prompt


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

    assert enhanced["prompt"] == "enhance/v1"
    assert cleaned["prompt"] is None
    assert translated["prompt"] == "translate/v1"


def test_prompt_version_is_logged_with_the_usage(client, ai, caplog):
    caplog.set_level("INFO")

    client.post("/format/doc", files=md())

    [usage] = [r for r in caplog.records if hasattr(r, "prompt_tokens")]
    assert usage.prompt == "enhance/v1"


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
