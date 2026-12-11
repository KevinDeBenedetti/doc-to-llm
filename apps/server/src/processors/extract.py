"""The `extract` processor: the document as an object matching the caller's JSON Schema.

One call when the document fits one reply budget (`fits_one_call`), else one
call per chunk, LLM_CONCURRENCY at a time, then a merging call. Only the
final value is validated against the schema, formats included: a part may
miss required values the rest of the document gives. The schema is checked
before any job is stored: only local `$ref`s that resolve, none fetched, no
dynamic references nor regular expressions.
"""

import json
import math
from contextlib import aclosing
from dataclasses import asdict
from typing import Annotated, Any, Literal

from jsonschema import SchemaError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, Field, field_validator
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from src.core.config import settings
from src.domain.document import Document
from src.domain.ports import Artifact, ChatModel, RunContext, params_of
from src.services.concurrency import map_bounded
from src.services.prompts import fence, load_prompt
from src.services.structured import ask_for_json, json_call_tokens, parse_json
from src.services.usage import TokenUsage
from src.services.vitepress import (
    CHARS_PER_TOKEN,
    fits_one_call,
    reply_budget,
    split_into_chunks,
)

EXTRACT_PROMPT = load_prompt("extract", "v1")

# A schema's size, as compact JSON in UTF-8.
MAX_SCHEMA_BYTES = 20 * 1024
# Validation errors shown to the model when it is asked again.
MAX_ERRORS = 20
Stage = Literal["whole", "part", "merge"]
# The URI a caller's schema is registered under, to resolve its `$ref`s.
BASE_URI = "urn:doc-to-llm:schema"


# A schema nests at most this deep: deeper is refused, not recursed into.
MAX_SCHEMA_DEPTH = 64
# Keywords whose value is data, never a schema: nothing in them is a keyword.
DATA_KEYWORDS = frozenset({"const", "enum", "default", "examples"})
# Keywords whose value maps names to schemas: its keys are names.
SCHEMA_MAPS = frozenset(
    {"properties", "$defs", "definitions", "dependentSchemas", "patternProperties"}
)
# Refused: a dynamic reference cannot be checked before the run, and a
# caller's regular expression, run on the model's reply, could stall the
# service for every tenant (Python's `re` cannot be interrupted).
REFUSED_KEYWORDS = {
    "$dynamicRef": "dynamic references",
    "$recursiveRef": "dynamic references",
    "pattern": "regular expressions",
    "patternProperties": "regular expressions",
}


def _keywords(schema: dict[str, Any]) -> tuple[list[str], set[str]]:
    """The schema's `$ref`s and the refused keywords it uses, walked without
    recursion; ValueError past MAX_SCHEMA_DEPTH."""
    refs: list[str] = []
    refused: set[str] = set()
    stack: list[tuple[Any, int]] = [(schema, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_SCHEMA_DEPTH:
            raise ValueError(f"schema nests deeper than {MAX_SCHEMA_DEPTH} levels")
        if isinstance(node, list):
            stack += [(item, depth + 1) for item in node]
            continue
        if not isinstance(node, dict):
            continue
        for key, value in node.items():
            if key in DATA_KEYWORDS:
                continue
            if key in REFUSED_KEYWORDS:
                refused.add(REFUSED_KEYWORDS[key])
            if key == "$ref" and isinstance(value, str):
                refs.append(value)
            if key in SCHEMA_MAPS and isinstance(value, dict):
                stack += [(item, depth + 2) for item in value.values()]
            else:
                stack.append((value, depth + 1))
    return refs, refused


def _check_refs(schema: dict[str, Any], refs: list[str]) -> None:
    """Each `$ref` local, resolving, and not a loop of references; ValueError else."""
    if remote := [ref for ref in refs if not ref.startswith("#")]:
        raise ValueError(f"schema may use only local $ref (#...), not {remote[0]!r}")
    resource = Resource.from_contents(schema, default_specification=DRAFT202012)
    resolver = Registry().with_resource(BASE_URI, resource).resolver(BASE_URI)
    for ref in refs:
        seen = {ref}
        target: Any = ref
        while isinstance(target, str):
            try:
                contents = resolver.lookup(target).contents
            except Unresolvable:
                raise ValueError(
                    f"schema's $ref {target!r} points to nothing"
                ) from None
            target = contents.get("$ref") if isinstance(contents, dict) else None
            if not isinstance(target, str):
                break
            if target in seen:
                raise ValueError(f"schema's $ref {ref!r} loops back to itself")
            seen.add(target)


def schema_validator(schema: dict[str, Any]) -> Validator:
    """A validator of `schema` that checks formats, with a registry that
    retrieves nothing."""
    cls = validator_for(schema)
    return cls(schema, registry=Registry(), format_checker=cls.FORMAT_CHECKER)


class ExtractParams(BaseModel):
    # `schema` in the request: the attribute name would shadow BaseModel's.
    model_config = ConfigDict(extra="forbid")

    json_schema: dict[str, Any] = Field(alias="schema")
    instructions: Annotated[str, Field(min_length=1, max_length=500)] | None = None

    @field_validator("json_schema")
    @classmethod
    def _valid_schema(cls, schema: dict[str, Any]) -> dict[str, Any]:
        refs, refused = _keywords(schema)
        size = len(json.dumps(schema, separators=(",", ":")).encode())
        if size > MAX_SCHEMA_BYTES:
            raise ValueError(
                f"schema has {size} bytes; at most {MAX_SCHEMA_BYTES // 1024} KB"
            )
        if refused:
            raise ValueError(f"schema may not use {' or '.join(sorted(refused))}")
        _check_refs(schema, refs)
        try:
            validator_for(schema).check_schema(schema)
        except SchemaError as error:
            raise ValueError(
                f"schema is not a valid JSON Schema: {error.message}"
            ) from None
        return schema


def schema_errors(validator: Validator, value: Any) -> list[str]:
    """Where and how `value` breaks the schema, at most MAX_ERRORS."""
    errors = sorted(validator.iter_errors(value), key=lambda e: e.json_path)
    return [f"{error.json_path}: {error.message}" for error in errors[:MAX_ERRORS]]


def extract_prompt(stage: Stage, text: str, params: ExtractParams) -> tuple[str, str]:
    """The system and user messages that ask for the value in `text`."""
    return EXTRACT_PROMPT.render(
        stage=stage,
        schema=json.dumps(params.json_schema, indent=1, ensure_ascii=False),
        instructions=fence(params.instructions, "instructions")
        if params.instructions
        else "",
        document=fence(text),
    )


def _budget(text: str, params: ExtractParams) -> int:
    """A reply's max_tokens: the text's budget and the schema's size again."""
    schema = json.dumps(params.json_schema, ensure_ascii=False)
    return reply_budget(text) + math.ceil(len(schema) / CHARS_PER_TOKEN)


async def _ask(
    llm: ChatModel,
    stage: Stage,
    text: str,
    params: ExtractParams,
    usage: TokenUsage,
) -> Any:
    validator = schema_validator(params.json_schema)

    def checked(content: str) -> Any:
        value = parse_json(content)
        if stage != "part" and (errors := schema_errors(validator, value)):
            raise ValueError("it does not validate: " + "; ".join(errors))
        return value

    system, user = extract_prompt(stage, text, params)
    return await ask_for_json(
        llm,
        EXTRACT_PROMPT.id,
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        checked,
        usage,
        temperature=0,
        max_tokens=_budget(text, params),
    )


async def extract_value(
    llm: ChatModel, doc: Document, params: ExtractParams
) -> tuple[Any, TokenUsage]:
    """The validated value of `doc` and the tokens spent.

    A chunk whose call fails, or whose reply is invalid twice, fails the step.
    """
    usage = TokenUsage()
    text = doc.to_markdown()
    if fits_one_call(text):
        value = await _ask(llm, "whole", text, params, usage)
        usage.log("Extraction", 1, EXTRACT_PROMPT.id)
        return value, usage
    chunks = split_into_chunks(text)
    parts: list[Any] = [None] * len(chunks)
    outcomes = map_bounded(
        chunks,
        lambda chunk: _ask(llm, "part", chunk, params, usage),
        settings.llm_concurrency,
    )
    # aclosing: raising out of the loop cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            if outcome.error is not None:
                raise outcome.error
            parts[outcome.index] = outcome.value
    merged = "\n\n".join(
        f"Part {number}/{len(parts)}:\n{json.dumps(part, ensure_ascii=False)}"
        for number, part in enumerate(parts, start=1)
    )
    value = await _ask(llm, "merge", merged, params, usage)
    usage.log("Extraction", len(chunks) + 1, EXTRACT_PROMPT.id)
    return value, usage


class Extract:
    name = "extract"
    params_model = ExtractParams

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The tokens one run on `doc` spends at most, asking again included.

        The merge's input is not known before the parts are read: it is
        estimated as the parts' reply budgets, so that one is approximate.
        """
        params = params_of(params, ExtractParams)
        text = doc.to_markdown()

        def call(stage: Stage, part: str) -> int:
            system, user = extract_prompt(stage, part, params)
            return json_call_tokens(system, user, _budget(part, params))

        if fits_one_call(text):
            return call("whole", text)
        chunks = split_into_chunks(text)
        stand_in = "x" * (
            sum(_budget(chunk, params) for chunk in chunks) * CHARS_PER_TOKEN
        )
        return sum(call("part", chunk) for chunk in chunks) + call("merge", stand_in)

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, ExtractParams)
        value, usage = await extract_value(ctx.llm, doc, params)
        return Artifact(
            document=doc,
            usage=asdict(usage),
            data={
                "extracted": value,
                "prompt": EXTRACT_PROMPT.id,
                "model": settings.openai_model,
            },
        )
