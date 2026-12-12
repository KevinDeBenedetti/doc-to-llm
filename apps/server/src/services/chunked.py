"""One LLM call per chunk of a document, run under one set of failure rules.

`rewrite_each` is for the steps that rewrite every chunk and join the
replies back into a document (enhance, translate, rewrite); `map_reduce` for
those that ask about every part, then merge the answers (summarize, extract).
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, Literal

from src.services.concurrency import map_bounded
from src.services.openai import ProviderUnavailable, is_systemic

logger = logging.getLogger(__name__)

# What the LLM made of one chunk; None when the token limit cut the reply.
ChunkCall = Callable[[str], Awaitable[str | None]]
# Why a reply cannot stand in for its source chunk, or None when it can.
ReplyCheck = Callable[[str, str], str | None]
# Told of each chunk as its call ends: its index, then how many have ended.
OnDone = Callable[[int, int], None]


@dataclass(frozen=True)
class Rewritten:
    """The chunks' replies joined in order, and the chunks that kept their source."""

    text: str
    warnings: list[str] = field(default_factory=list)
    # Why the step gave up on the provider and kept the source text, if it did.
    stopped: str | None = None


async def rewrite_each(
    chunks: Sequence[str],
    call: ChunkCall,
    *,
    step: str,
    concurrency: int,
    check: ReplyCheck | None = None,
    on_provider_failure: Literal["raise", "keep"] = "raise",
    on_done: OnDone | None = None,
) -> Rewritten:
    """Replace every chunk with its reply, `concurrency` calls at a time.

    A chunk whose reply the token limit cut, whose call failed or whose reply
    `check` refuses keeps its source text, with a warning naming `step`: a
    long document degrades one chunk at a time.

    A systemic provider error (key, model) cancels the pending calls, and so
    does the provider unavailable for every chunk. With `"raise"` they fail
    the step; with `"keep"` the chunks not done keep their source text, and
    `stopped` says why in one warning.
    """
    replies = list(chunks)
    problems: dict[int, str] = {}
    unavailable: list[ProviderUnavailable] = []
    stopped: str | None = None
    done = 0
    outcomes = map_bounded(chunks, call, concurrency)
    # aclosing: raising out of the loop cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            label = f"chunk {outcome.index + 1}/{len(chunks)}"
            error = outcome.error
            if error is not None and is_systemic(error):
                if on_provider_failure == "raise":
                    raise error
                logger.error("AI provider refused, %s stopped", step, exc_info=error)
                stopped = f"{step} stopped: the AI provider refused the call"
                break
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
            done += 1
            if on_done:
                on_done(outcome.index, done)
    if chunks and len(unavailable) == len(chunks):
        if on_provider_failure == "raise":
            raise unavailable[0]
        # Not one chunk got through: one warning says it all.
        stopped = f"{step} skipped: the AI service is unavailable"
        problems = {}
    warnings = [f"{problems[index]}, source text kept" for index in sorted(problems)]
    if stopped:
        warnings.append(stopped)
    return Rewritten("\n\n".join(replies), warnings, stopped)


async def map_reduce[P, R, T](
    parts: Sequence[P],
    ask: Callable[[P], Awaitable[R]],
    merge: Callable[[list[R]], Awaitable[T]],
    *,
    concurrency: int,
) -> T:
    """`merge` of the replies to every part, in part order.

    The parts are asked `concurrency` at a time. A part whose call fails fails
    the step and cancels the pending calls: an answer that left a part out
    would be wrong rather than degraded.
    """
    replies: list[Any] = [None] * len(parts)
    outcomes = map_bounded(parts, ask, concurrency)
    # aclosing: raising out of the loop cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            if outcome.error is not None:
                raise outcome.error
            replies[outcome.index] = outcome.value
    return await merge(replies)
