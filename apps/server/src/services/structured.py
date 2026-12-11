"""Replies the LLM gives as JSON, checked, and asked again once when invalid."""

import json
import math
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from src.core.telemetry import traced_completion
from src.domain.ports import ChatModel
from src.services.prompts import unfence
from src.services.usage import TokenUsage
from src.services.vitepress import CHARS_PER_TOKEN

# Every call for a JSON reply is made at most this often: once, then once more
# when the reply is invalid. Estimates count it.
ASKS = 2
# A reply wrapped in a code fence, as models often send JSON.
JSON_FENCE = re.compile(r"\A```[a-zA-Z]*\s*\n(.*)\n\s*```\Z", re.DOTALL)
# How much of the validation error the second ask shows the model.
MAX_ERROR_CHARS = 1000
# The most the second ask adds to the conversation besides the first reply.
REASK_CHARS = MAX_ERROR_CHARS + 200


class InvalidReply(Exception):
    """The LLM's reply to `prompt_id` had not the expected shape, asked twice."""

    def __init__(self, prompt_id: str) -> None:
        super().__init__(f"The reply to {prompt_id} was invalid twice")
        self.prompt_id = prompt_id


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_json(content: str) -> Any:
    """The JSON value of a reply; ValueError when it holds none.

    Tries, in turn: the reply (out of a code fence), then its text from the
    first `{` to the last `}`, then from the first `[` to the last `]`.
    NaN and Infinity are refused.
    """
    text = unfence(content, "").strip()
    if fenced := JSON_FENCE.match(text):
        text = fenced.group(1)
    candidates = [text]
    for opening, closing in ("{}", "[]"):
        start, end = text.find(opening), text.rfind(closing)
        if 0 <= start < end:
            candidates.append(text[start : end + 1])
    error: ValueError | None = None
    for candidate in candidates:
        try:
            return json.loads(candidate, parse_constant=_no_constant)
        except ValueError as failed:
            error = error or failed
    raise error or ValueError("empty reply")


def parse_reply[M: BaseModel](content: str, model: type[M]) -> M:
    """The reply as `model`; ValueError (pydantic's ValidationError) when it is not."""
    return model.model_validate(parse_json(content))


def json_call_tokens(system: str, user: str, budget: int) -> int:
    """The most one `ask_for_json` call spends, asked again included.

    Its prompt and reply budget twice (ASKS), and the first reply and the
    error sent back with the second ask.
    """
    prompt = math.ceil((len(system) + len(user)) / CHARS_PER_TOKEN)
    reask = math.ceil(REASK_CHARS / CHARS_PER_TOKEN)
    return ASKS * (prompt + budget) + budget + reask


async def ask_for_json[T](
    llm: ChatModel,
    prompt_id: str,
    messages: list[dict[str, str]],
    parse: Callable[[str], T],
    usage: TokenUsage,
    **kwargs: Any,
) -> T:
    """Call the LLM for a JSON reply `parse` accepts; once more when it does not.

    `parse` raises ValueError, with a message for the model, on an invalid
    reply. The second call shows the model its reply and that message. A
    reply the token limit cut counts as invalid. Both calls' tokens go to
    `usage`. Raises InvalidReply after a second invalid reply.
    """
    conversation = list(messages)
    for ask in range(ASKS):
        response = await traced_completion(llm, prompt_id, conversation, **kwargs)
        spent = response.get("usage") or {}
        usage.add(spent.get("prompt_tokens"), spent.get("completion_tokens"))
        choice = response["choices"][0]
        content = choice["message"]["content"] or ""
        if choice.get("finish_reason") == "length":
            problem = "the token limit cut it; reply more briefly"
        else:
            try:
                return parse(content)
            except ValueError as error:
                problem = str(error)[:MAX_ERROR_CHARS]
        if ask + 1 < ASKS:
            conversation += [
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": f"That reply is not the JSON asked for: "
                    f"{problem}\nReply again with the JSON only.",
                },
            ]
    raise InvalidReply(prompt_id)
