"""The declarative pipeline a caller asks for: processors, then exports.

Only the shape is checked here; that each name is a registered plugin, with
valid params, is the registry's job.
"""

from collections import Counter
from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.domain.document import Document
from src.domain.ports import Artifact, Processor, RunContext

# Plugin names and export formats: lowercase words joined by hyphens.
PluginName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")]

# Each step may call the LLM on every chunk: bound the pipeline.
MAX_STEPS = 10


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    processor: PluginName
    params: dict[str, Any] = Field(default_factory=dict)


class PipelineSpec(BaseModel):
    """`{"steps": [{"processor": "translate", "params": {...}}], "exports": ["vitepress"]}`

    No step is a valid pipeline: the document is extracted, then exported.
    """

    model_config = ConfigDict(extra="forbid")

    steps: Annotated[list[Step], Field(max_length=MAX_STEPS)]
    # Required: no default could name an exporter every registry has.
    exports: Annotated[list[PluginName], Field(min_length=1)]

    @field_validator("exports")
    @classmethod
    def _unique(cls, exports: list[str]) -> list[str]:
        if len(set(exports)) != len(exports):
            raise ValueError("each export format may appear once")
        return exports


async def run_steps(
    steps: Sequence[tuple[Processor, BaseModel]], doc: Document, ctx: RunContext
) -> Artifact:
    """Run resolved steps in order, each on the document the previous one made.

    The artifact holds the last step's document (None when it only derived
    data), every step's warnings in order, the tokens summed over the steps,
    and their data merged (a later key wins). A step followed by another must
    make a document.
    """
    current: Document | None = doc
    warnings: list[str] = []
    usage: Counter[str] = Counter()
    data: dict[str, Any] = {}
    for processor, params in steps:
        if current is None:
            raise ValueError(f"{processor.name} has no document to work on")
        artifact = await processor.run(current, params, ctx)
        current = artifact.document
        warnings += artifact.warnings
        usage.update(artifact.usage)
        data |= artifact.data
    return Artifact(document=current, warnings=warnings, usage=dict(usage), data=data)
