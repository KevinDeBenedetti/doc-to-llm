"""Prompts, loaded from versioned templates in src/prompts/<name>/<version>/.

Each version holds `system.jinja` and `user.jinja`. A change of wording is a
new version directory, so results and logs say which one produced them.
"""

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

PROMPTS_DIR = Path(__file__).parent.parent / "prompts"

OPEN_FENCE = "<document>"
CLOSE_FENCE = "</document>"
# Any spelling a model might read as the closing tag: case, inner spaces.
CLOSING_TAG = re.compile(r"<\s*/\s*document\s*>", re.IGNORECASE)

# Plain text, not HTML: no autoescape. StrictUndefined: a missing variable
# fails the render instead of leaving a hole in the prompt.
_templates = Environment(
    loader=FileSystemLoader(PROMPTS_DIR),
    undefined=StrictUndefined,
    autoescape=False,  # noqa: S701 - prompts are plain text sent to an LLM, never HTML
    keep_trailing_newline=False,
)


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str

    @property
    def id(self) -> str:
        """`<name>/<version>`, as reported in responses and logs."""
        return f"{self.name}/{self.version}"

    def render(self, **variables: str) -> tuple[str, str]:
        """The system and user messages, with `variables` filled in."""
        system, user = (
            _templates.get_template(f"{self.id}/{part}.jinja")
            .render(**variables)
            .strip()
            for part in ("system", "user")
        )
        return system, user


@cache
def load_prompt(name: str, version: str) -> Prompt:
    """Check both templates of a prompt exist, once, and return it."""
    for part in ("system", "user"):
        _templates.get_template(f"{name}/{version}/{part}.jinja")
    return Prompt(name, version)


def fence(content: str) -> str:
    """Wrap a document in the fence, so its text cannot pass for instructions.

    A closing tag inside the document is escaped: it cannot end the fence early.
    """
    escaped = CLOSING_TAG.sub("<\\/document>", content)
    return f"{OPEN_FENCE}\n{escaped}\n{CLOSE_FENCE}"


# The fence's tags as a model may echo them around its whole reply, on their
# own lines or against the text.
ECHOED_OPENING = re.compile(r"\A<\s*document\s*>", re.IGNORECASE)
ECHOED_CLOSING = re.compile(CLOSING_TAG.pattern + r"\Z", re.IGNORECASE)


def unfence(reply: str, content: str) -> str:
    """A model's reply to the fenced `content`, without the tags it echoed.

    Only tags around the whole reply go, and only those `content` does not
    start or end with itself.
    """
    text = reply.strip()
    if not ECHOED_OPENING.match(content.strip()):
        text = ECHOED_OPENING.sub("", text).lstrip()
    if not ECHOED_CLOSING.search(content.strip()):
        text = ECHOED_CLOSING.sub("", text).rstrip()
    return text
