"""The canonical Document every input is extracted into (ADR 1, GLOSSARY.md)."""

import re
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

BlockKind = Literal["heading", "paragraph", "list", "table", "code", "image", "formula"]


class Block(BaseModel):
    """One structural element of a document, in reading order."""

    model_config = ConfigDict(frozen=True)

    kind: BlockKind
    text: str
    level: Annotated[int, Field(ge=1, le=6)] | None = None
    # Provenance, for citations: 1-based page and box on it.
    page: Annotated[int, Field(ge=1)] | None = None
    bbox: tuple[float, float, float, float] | None = None
    # The block's source when the input was Markdown, so it renders back as it
    # came; other extractors leave it unset and the block renders from `text`.
    markdown: str | None = None

    def to_markdown(self) -> str:
        if self.markdown is not None:
            return self.markdown
        match self.kind:
            case "heading":
                return f"{'#' * (self.level or 1)} {self.text}"
            case "code":
                runs = re.findall(r"`{3,}", self.text)
                fence = "`" * max([3, *(len(run) + 1 for run in runs)])
                return f"{fence}\n{self.text}\n{fence}"
            case "formula":
                return f"$$\n{self.text}\n$$"
            case _:
                # Paragraphs, lists and tables carry Markdown text; an image
                # carries its alternative text.
                return self.text


class SourceInfo(BaseModel):
    """Where a document came from."""

    model_config = ConfigDict(frozen=True)

    filename: str
    mime: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(ge=0)]
    pages: Annotated[int, Field(ge=1)] | None = None


class Document(BaseModel):
    """A source, its metadata (title, author, language…) and its blocks."""

    id: UUID = Field(default_factory=uuid4)
    source: SourceInfo
    metadata: dict[str, str] = Field(default_factory=dict)
    blocks: list[Block] = Field(default_factory=list)

    def to_markdown(self) -> str:
        """The blocks as Markdown, separated by one blank line."""
        return "\n\n".join(block.to_markdown() for block in self.blocks)
