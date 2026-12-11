"""The `html` exporter: a preview page in which the document can run no script.

Three layers, each enough on its own against a script in model output:
the Markdown is rendered with raw HTML off (an HTML tag in the text is shown
as text) and only safe link targets; the result is sanitized with nh3 to an
allow-list of tags and attributes; and the page's Content-Security-Policy
forbids every script. The title goes through Jinja2's autoescaping.

The page fetches nothing: an image is shown as its alternative text, so a
URL in model output cannot make the reader's browser call a server.
"""

from pathlib import Path
from typing import Any

import nh3
from jinja2 import Environment, FileSystemLoader
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.token import Token
from markupsafe import Markup

from src.domain.document import Document
from src.domain.ports import Artifact
from src.exporters.markdown import require_document

TEMPLATES = Path(__file__).parent / "templates"
# Nothing runs and nothing is fetched; only the template's <style> and the
# table cells' text-align apply.
POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
)
TAGS = {
    *(f"h{level}" for level in range(1, 7)),
    "p", "br", "hr", "em", "strong", "s", "del", "code", "pre", "blockquote",
    "ul", "ol", "li", "a", "table", "thead", "tbody", "tr", "th", "td",
}  # fmt: skip
ATTRIBUTES = {
    "a": {"href", "title"},
    "ol": {"start"},
    # A column's alignment, its only style property (STYLE_PROPERTIES).
    "th": {"style"},
    "td": {"style"},
}
STYLE_PROPERTIES = {"text-align"}
URL_SCHEMES = {"http", "https", "mailto"}

# CommonMark with tables and strikethrough; `html` off: tags in the text stay text.
_markdown = (
    MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough")
)


def _image_as_text(
    renderer: Any, tokens: list[Token], index: int, options: Any, env: Any
) -> str:
    """An image as its alternative text: the page loads nothing."""
    return f"[Image: {escapeHtml(tokens[index].content)}]"


_markdown.add_render_rule("image", _image_as_text)
_templates = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)


def safe_html(markdown: str) -> str:
    """`markdown` as sanitized HTML: only TAGS, ATTRIBUTES and URL_SCHEMES."""
    return nh3.clean(
        _markdown.render(markdown),
        tags=TAGS,
        attributes=ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        filter_style_properties=STYLE_PROPERTIES,
        link_rel="noopener noreferrer",
    )


def _title(doc: Document) -> str:
    title = doc.metadata.get("title")
    return str(title) if title else doc.source.filename


class HtmlExporter:
    format = "html"
    media_type = "text/html; charset=utf-8"

    def export(self, artifact: Artifact) -> bytes:
        doc = require_document(artifact, self.format)
        page = _templates.get_template("preview.html.jinja").render(
            language=str(doc.metadata.get("language") or "en"),
            policy=POLICY,
            title=_title(doc),
            # Sanitized above: marked safe so autoescaping leaves its tags.
            body=Markup(safe_html(doc.to_markdown())),  # noqa: S704
        )
        return page.encode("utf-8")
