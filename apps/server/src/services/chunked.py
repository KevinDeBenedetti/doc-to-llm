"""One LLM call per chunk of a document, run under one set of failure rules.

`rewrite_each` is for the steps that rewrite every chunk and join the
replies back into a document (translate, rewrite).
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field

from src.services.concurrency import map_bounded
from src.services.openai import ProviderUnavailable, is_systemic

logger = logging.getLogger(__name__)

# What the LLM made of one chunk; None when the token limit cut the reply.
ChunkCall = Callable[[str], Awaitable[str | None]]
# Why a reply cannot stand in for its source chunk, or None when it can.
ReplyCheck = Callable[[str, str], str | None]


@dataclass(frozen=True)
class Rewritten:
    """The chunks' replies joined in order, and the chunks that kept their source."""

    text: str
    warnings: list[str] = field(default_factory=list)


async def rewrite_each(
    chunks: Sequence[str],
    call: ChunkCall,
    *,
    step: str,
    concurrency: int,
    check: ReplyCheck | None = None,
) -> Rewritten:
    """Replace every chunk with its reply, `concurrency` calls at a time.

    A chunk whose reply the token limit cut, whose call failed or whose reply
    `check` refuses keeps its source text, with a warning naming `step`: a
    long document degrades one chunk at a time. A systemic provider error
    (key, model) fails the step and cancels the pending calls; so does the
    provider unavailable for every chunk.
    """
    replies = list(chunks)
    problems: dict[int, str] = {}
    unavailable: list[ProviderUnavailable] = []
    outcomes = map_bounded(chunks, call, concurrency)
    # aclosing: raising out of the loop cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            label = f"chunk {outcome.index + 1}/{len(chunks)}"
            error = outcome.error
            if error is not None and is_systemic(error):
                raise error
            if error is not None:
                if isinstance(error, ProviderUnavailable):
                    unavailable.append(error)
                logger.error("%s failed for %s", step, label, exc_info=error)
                problems[outcome.index] = f"{step} failed on {label}"
            elif outcome.value is None:
                logger.warning("%s truncated by the token limit for %s", step, label)
                problems[outcome.index] = f"{step} truncated (token limit) on {label}"
            elif check and (problem := check(chunks[outcome.index], outcome.value)):
                problems[outcome.index] = f"{step} {problem} on {label}"
            else:
                replies[outcome.index] = outcome.value
    if chunks and len(unavailable) == len(chunks):
        raise unavailable[0]
    warnings = [f"{problems[index]}, source text kept" for index in sorted(problems)]
    return Rewritten("\n\n".join(replies), warnings)
