"""The ports plugins implement (ADR 1): extract, process, export.

A processor that calls the LLM may also estimate its run (`TokenEstimator`).

A plugin meets a port by shape (`typing.Protocol`); it subclasses nothing.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from src.domain.document import Document

# A progress event, as the streaming routes send it: {"status", "progress", …}.
Event = dict[str, Any]


@runtime_checkable
class ChatModel(Protocol):
    """The LLM a processor may call: an OpenAI-style chat completion."""

    # `messages` is in the provider's format: [{"role": ..., "content": ...}].
    async def chat_completion(self, messages: Any, **kwargs: Any) -> dict[str, Any]: ...


async def ignore_event(event: Event) -> None:
    """A progress sink that drops every event."""
    return None


# Where a step sends its progress events.
Emit = Callable[[Event], Awaitable[None]]


@dataclass
class RunContext:
    """What a processor gets besides its input: the LLM and a progress sink."""

    llm: ChatModel
    emit: Emit = field(default=ignore_event)
    # LLM calls one step runs at once on the chunks of a document.
    llm_concurrency: int = 4


@dataclass(frozen=True)
class ExtractOptions:
    """Hints for extraction; extractors ignore the ones they cannot use."""

    filename: str | None = None
    language: str | None = None


class ExtractionError(ValueError):
    """The input cannot be read as the format its extractor handles."""


class Artifact(BaseModel):
    """What a processor produces: a new document, or derived data."""

    document: Document | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    # Tokens the step spent: prompt_tokens, completion_tokens, total_tokens.
    usage: dict[str, int] = Field(default_factory=dict)


def params_of[P: BaseModel](params: BaseModel, model: type[P]) -> P:
    """A processor's params as its own model; the registry validated them so."""
    if not isinstance(params, model):
        raise TypeError(f"Expected {model.__name__}, got {type(params).__name__}")
    return params


@runtime_checkable
class Extractor(Protocol):
    # Read-only members, so a plugin may declare them as plain class attributes.
    @property
    def name(self) -> str: ...
    @property
    def mime_types(self) -> frozenset[str]: ...

    async def extract(self, data: BinaryIO, options: ExtractOptions) -> Document: ...


@runtime_checkable
class Processor(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def params_model(self) -> type[BaseModel]: ...

    async def run(
        self, doc: Document, params: BaseModel, ctx: RunContext
    ) -> Artifact: ...


@runtime_checkable
class TokenEstimator(Protocol):
    """A processor that calls the LLM may say what its run would spend (#131)."""

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The most one run on `doc` spends, prompts and replies, calling nothing.

        Retries (the SDK's, a job's next attempt) spend it again.
        """
        ...


@runtime_checkable
class Exporter(Protocol):
    @property
    def format(self) -> str: ...
    @property
    def media_type(self) -> str: ...

    def export(self, artifact: Artifact) -> bytes | AsyncIterator[bytes]: ...
