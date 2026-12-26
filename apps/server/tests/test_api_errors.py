"""Every error answers {"code", "detail"}: a stable code and an English detail."""

import tomllib
from pathlib import Path

import pytest

from src.core.config import settings
from src.services.vitepress import (
    FRONTMATTER_DEFAULTS,
    add_vitepress_utilities,
    format_vitepress_markdown,
)
from tests.test_detect import PDF_BYTES, PLAIN_ZIP

TRANSLATE = {"source_language": "fr", "target_language": "en"}


def md(content="# Titre", name="doc.md"):
    return {"file": (name, content.encode(), "text/markdown")}


CASES = [
    (
        "no key",
        lambda c: c.post("/format/doc", files=md(), headers={"X-API-Key": ""}),
        401,
        "invalid_api_key",
    ),
    (
        "not markdown",
        lambda c: c.post("/format/doc", files=md(name="doc.txt")),
        400,
        "not_markdown",
    ),
    (
        "not utf-8",
        lambda c: c.post(
            "/format/doc", files={"file": ("doc.md", b"\xff\xfe", "text/markdown")}
        ),
        400,
        "not_utf8",
    ),
    (
        "translate: not utf-8",
        lambda c: c.post(
            "/translate-file",
            files={"file": ("doc.md", b"\xff\xfe", "text/markdown")},
            data=TRANSLATE,
        ),
        400,
        "not_utf8",
    ),
    (
        "translate: HTML",
        lambda c: c.post(
            "/translate-file", files=md("<html></html>", "page.html"), data=TRANSLATE
        ),
        415,
        "unsupported_type",
    ),
    (
        "translate: PDF",
        lambda c: c.post(
            "/translate-file",
            files={"file": ("report.pdf", PDF_BYTES, "application/pdf")},
            data=TRANSLATE,
        ),
        415,
        "unsupported_type",
    ),
    (
        "translate: archive",
        lambda c: c.post(
            "/translate-file",
            files={"file": ("a.zip", PLAIN_ZIP, "application/zip")},
            data=TRANSLATE,
        ),
        415,
        "unsupported_type",
    ),
    (
        "translate: text named as a PDF",
        lambda c: c.post(
            "/translate-file", files=md("# Title", "report.pdf"), data=TRANSLATE
        ),
        415,
        "type_mismatch",
    ),
    (
        "model refused",
        lambda c: c.post(
            "/translate-file", files=md(), data={**TRANSLATE, "model_name": "x"}
        ),
        400,
        "model_not_allowed",
    ),
    (
        "bad language",
        lambda c: c.post(
            "/translate-file",
            files=md(),
            data={**TRANSLATE, "source_language": "French"},
        ),
        422,
        "invalid_request",
    ),
    ("unknown route", lambda c: c.get("/nowhere"), 404, "not_found"),
]


@pytest.mark.parametrize(
    ("name", "call", "status", "code"), CASES, ids=[c[0] for c in CASES]
)
def test_errors_carry_a_stable_code_and_an_english_detail(
    client, name, call, status, code
):
    response = call(client)

    assert response.status_code == status
    body = response.json()
    assert body["code"] == code
    assert body["detail"]
    assert not any(
        word in str(body["detail"]) for word in ["fichier", "Erreur", "doit"]
    )


def test_upload_over_the_size_limit_has_its_code(client, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_bytes", 4)

    response = client.post("/format/doc", files=md("# Titre long"))

    assert response.json()["code"] == "file_too_large"


def test_rate_limit_and_token_budget_have_their_codes(client, monkeypatch):
    monkeypatch.setattr(settings, "max_run_tokens", 1)
    assert (
        client.post("/format/doc", files=md()).json()["code"] == "token_budget_exceeded"
    )

    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)
    assert client.post("/format/doc", files=md()).json()["code"] == "rate_limited"


def test_openapi_shows_the_pyproject_version(client):
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())

    info = client.get("/openapi.json").json()["info"]

    assert info["version"] == pyproject["project"]["version"]


def test_frontmatter_defaults_are_the_same_with_or_without_a_frontmatter():
    created = add_vitepress_utilities("# Titre")
    completed = format_vitepress_markdown("---\ntitle: T\n---\n# Titre")

    expected = [f"{key}: {value}" for key, value in FRONTMATTER_DEFAULTS.items()]
    assert created.split("\n")[1:4] == expected
    assert completed.split("\n")[2:5] == expected
    assert "outline: deep" in expected
