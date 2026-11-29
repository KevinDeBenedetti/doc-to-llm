import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass


@dataclass
class Outcome[T]:
    """How the call on one item ended: its `value`, or the `error` it raised."""

    index: int
    value: T | None = None
    error: Exception | None = None


async def map_bounded[I, T](
    items: Sequence[I], call: Callable[[I], Awaitable[T]], limit: int
) -> AsyncGenerator[Outcome[T]]:
    """Run `call` on every item, at most `limit` at once, yielding as each ends.

    Outcomes come in completion order; `index` says which item each one is
    for. An error is yielded, never raised, so one failed item does not stop
    the others. Closing the generator (`contextlib.aclosing`) cancels the
    calls still pending.
    """
    semaphore = asyncio.Semaphore(max(1, limit))

    async def run(index: int, item: I) -> Outcome[T]:
        async with semaphore:
            try:
                return Outcome(index, value=await call(item))
            except Exception as e:  # noqa: BLE001 - handed to the caller as an Outcome
                return Outcome(index, error=e)

    tasks = [asyncio.create_task(run(i, item)) for i, item in enumerate(items)]
    try:
        for next_done in asyncio.as_completed(tasks):
            yield await next_done
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
