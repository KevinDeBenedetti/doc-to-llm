"""Extractors run in a child process with limits (#123).

The fake extractors live at module level: the child process imports them.
"""

import asyncio
import io
import multiprocessing
import os
import pickle
import socket
import sys
import time

import pytest

from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractionError
from src.services.isolation import Limits, run_isolated

# Short enough for the hanging extractor, long enough to start a child.
LIMITS = Limits(timeout_seconds=5.0, memory_bytes=512 * 1024 * 1024)


class Paragraph:
    """Reads the bytes as one paragraph."""

    name = "paragraph"
    mime_types = frozenset({"text/markdown"})

    async def extract(self, data, options):
        raw = data.read()
        source = SourceInfo(
            filename=options.filename,
            mime="text/markdown",
            sha256="0" * 64,
            size=len(raw),
        )
        return Document(
            source=source, blocks=[Block(kind="paragraph", text=raw.decode())]
        )


class Raises(Paragraph):
    async def extract(self, data, options):
        raise RuntimeError("parser bug on " + data.read().decode())


class Refuses(Paragraph):
    async def extract(self, data, options):
        raise ExtractionError("The document must be UTF-8 encoded")


class Hangs(Paragraph):
    async def extract(self, data, options):
        time.sleep(60)  # noqa: ASYNC251 - blocks, as a stuck native parser would


class Exits(Paragraph):
    async def extract(self, data, options):
        os._exit(3)


class Allocates(Paragraph):
    """Reads the file once it holds 2 GiB: only the memory limit stops it."""

    async def extract(self, data, options):
        hoard = bytearray(2 * 1024 * 1024 * 1024)
        assert len(hoard)
        return await super().extract(data, options)


class Connects(Paragraph):
    """Reads the file as the error its socket raised."""

    async def extract(self, data, options):
        try:
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
        except OSError as error:
            return await super().extract(io.BytesIO(str(error).encode()), options)
        return await super().extract(io.BytesIO(b"socket opened"), options)


class ListsModules(Paragraph):
    """Reads the file as the names of the modules its process has loaded."""

    async def extract(self, data, options):
        names = "\n".join(sys.modules)
        return await super().extract(io.BytesIO(names.encode()), options)


def run(extractor, data=b"Hello", limits=LIMITS):
    return asyncio.run(run_isolated(extractor, data, "doc.md", limits))


def test_an_extractor_reads_the_file_in_a_child_process():
    doc = run(Paragraph(), b"Bonjour")

    assert [block.text for block in doc.blocks] == ["Bonjour"]
    assert doc.source.filename == "doc.md"


def test_the_child_loads_neither_the_plugins_nor_the_llm_sdk():
    loaded = set(run(ListsModules()).blocks[0].text.split("\n"))

    assert "src.services.isolation" in loaded
    assert not loaded & {"src.core.plugins", "openai", "fastapi", "opentelemetry"}


def test_an_extraction_error_keeps_its_message():
    with pytest.raises(ExtractionError, match="must be UTF-8"):
        run(Refuses())


@pytest.mark.parametrize(
    "extractor",
    [
        Raises(),
        Exits(),
        pytest.param(
            Allocates(),
            marks=pytest.mark.skipif(
                sys.platform == "darwin", reason="macOS does not enforce RLIMIT_AS"
            ),
        ),
    ],
    ids=["raises", "exits", "allocates"],
)
def test_a_failing_extractor_fails_its_file_only(extractor):
    with pytest.raises(ExtractionError, match="could not be read") as error:
        run(extractor, b"secret text")

    assert "secret text" not in str(error.value)
    assert [block.text for block in run(Paragraph()).blocks] == ["Hello"]


def test_an_extractor_opens_no_internet_socket():
    doc = run(Connects())

    assert [block.text for block in doc.blocks] == [
        "Network access is disabled during extraction"
    ]


def test_an_extractor_that_hangs_is_killed_at_the_timeout():
    started = time.monotonic()

    with pytest.raises(ExtractionError, match="took too long"):
        run(
            Hangs(),
            limits=Limits(timeout_seconds=2.0, memory_bytes=LIMITS.memory_bytes),
        )

    assert time.monotonic() - started < 10
    assert [block.text for block in run(Paragraph()).blocks] == ["Hello"]


@pytest.mark.parametrize(
    "raw",
    [
        pickle.dumps(("document", "anything")),
        b'{"kind": "document", "document": {"blocks": "not a list"}}',
        b'{"kind": "failed", "error_type": "Error: with the file text"}',
    ],
    ids=["pickle", "invalid-document", "error-message"],
)
def test_a_report_that_is_not_valid_json_of_its_shape_is_no_report(raw):
    from src.services.isolation import _wait

    receiver, sender = multiprocessing.Pipe(duplex=False)
    sender.send_bytes(raw)
    sender.close()

    assert _wait(receiver, LIMITS) == "no report"
