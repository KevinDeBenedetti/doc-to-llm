import asyncio

import pytest

from src.services.chunked import map_reduce, rewrite_each
from src.services.openai import ProviderError, ProviderUnavailable


def run(chunks, call, **options):
    options.setdefault("step", "Rewrite")
    options.setdefault("concurrency", 4)
    return asyncio.run(rewrite_each(chunks, call, **options))


async def upper(chunk):
    return chunk.upper()


def test_the_replies_are_joined_in_the_order_of_their_chunks():
    async def slow_first(chunk):
        # The first chunk ends last: the result still starts with it.
        await asyncio.sleep(0.02 if chunk == "a" else 0)
        return chunk.upper()

    result = run(["a", "b", "c"], slow_first)

    assert result.text == "A\n\nB\n\nC"
    assert result.warnings == []


def test_a_cut_or_failed_reply_keeps_its_source_text_with_a_warning():
    async def call(chunk):
        if chunk == "cut":
            return None
        if chunk == "fails":
            raise RuntimeError("boom")
        return chunk.upper()

    result = run(["ok", "cut", "fails"], call, step="Translation")

    assert result.text == "OK\n\ncut\n\nfails"
    assert result.warnings == [
        "Translation truncated (token limit) on chunk 2/3, source text kept",
        "Translation failed on chunk 3/3, source text kept",
    ]


def test_a_reply_the_check_refuses_keeps_its_source_text():
    def check(source, reply):
        return "dropped a code block" if source == "code" else None

    result = run(["text", "code"], upper, check=check)

    assert result.text == "TEXT\n\ncode"
    assert result.warnings == [
        "Rewrite dropped a code block on chunk 2/2, source text kept"
    ]


def test_at_most_concurrency_calls_run_at_once():
    running = peak = 0

    async def call(chunk):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return chunk

    run([str(n) for n in range(10)], call, concurrency=3)

    assert peak == 3


def test_a_systemic_provider_error_fails_the_step():
    async def call(chunk):
        raise ProviderError("bad key")

    with pytest.raises(ProviderError, match="bad key"):
        run(["a", "b"], call)


def test_the_provider_unavailable_for_every_chunk_fails_the_step():
    async def call(chunk):
        raise ProviderUnavailable("down")

    with pytest.raises(ProviderUnavailable):
        run(["a", "b"], call)


def test_the_provider_unavailable_for_some_chunks_only_warns():
    async def call(chunk):
        if chunk == "b":
            raise ProviderUnavailable("down")
        return chunk.upper()

    result = run(["a", "b"], call)

    assert result.text == "A\n\nb"
    assert result.warnings == ["Rewrite failed on chunk 2/2, source text kept"]


def test_no_chunk_gives_an_empty_text():
    assert run([], upper).text == ""


def test_keep_mode_stops_on_a_systemic_error_and_keeps_every_source():
    async def call(chunk):
        raise ProviderError("bad key")

    result = run(["a", "b"], call, step="Enhancement", on_provider_failure="keep")

    assert result.text == "a\n\nb"
    assert result.warnings == ["Enhancement stopped: the AI provider refused the call"]
    assert result.stopped == "Enhancement stopped: the AI provider refused the call"


def test_keep_mode_says_once_that_the_provider_was_unavailable_for_every_chunk():
    async def call(chunk):
        raise ProviderUnavailable("down")

    result = run(["a", "b"], call, step="Enhancement", on_provider_failure="keep")

    assert result.text == "a\n\nb"
    assert result.warnings == ["Enhancement skipped: the AI service is unavailable"]
    assert result.stopped == "Enhancement skipped: the AI service is unavailable"


def test_on_done_hears_of_every_chunk_as_it_ends():
    heard = []

    async def call(chunk):
        if chunk == "fails":
            raise RuntimeError("boom")
        return chunk

    result = run(
        ["a", "fails", "c"], call, on_done=lambda index, done: heard.append(done)
    )

    assert heard == [1, 2, 3]
    assert result.stopped is None


def reduce(parts, ask, merge, concurrency=4):
    return asyncio.run(map_reduce(parts, ask, merge, concurrency=concurrency))


def test_the_merge_gets_every_reply_in_the_order_of_its_part():
    async def ask(part):
        # The first part ends last: the merge still gets it first.
        await asyncio.sleep(0.02 if part == "a" else 0)
        return part.upper()

    async def merge(replies):
        return "+".join(replies)

    assert reduce(["a", "b", "c"], ask, merge) == "A+B+C"


def test_a_part_that_fails_fails_the_step_and_cancels_the_others():
    finished = []

    async def ask(part):
        if part == "fails":
            raise RuntimeError("boom")
        await asyncio.sleep(0.05)
        finished.append(part)

    async def merge(replies):
        raise AssertionError("no merge without every part")

    async def run_and_wait():
        with pytest.raises(RuntimeError, match="boom"):
            await map_reduce(["fails", "b", "c"], ask, merge, concurrency=3)
        await asyncio.sleep(0.1)

    asyncio.run(run_and_wait())
    assert finished == []
