"""Extraction of an uploaded file into a Document (#85).

The type comes from the bytes (`src/extractors/detect.py`), and only the types
a registered extractor reads get through. Each file is extracted once: the
documents are cached by the SHA-256 of the bytes and the extractor's name.

Each extractor runs in a child process started for its file (#123), under a
memory and CPU limit, without Python sockets, killed at a wall-clock timeout: a
parser that crashes, hangs or eats memory fails that one file.
"""

import asyncio
import hashlib
import io
import logging
import math
import multiprocessing
import resource
import socket
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.core.config import settings
from src.core.plugins import PLUGINS, Registry, UnknownPlugin
from src.domain.document import Document
from src.domain.ports import ExtractionError, ExtractOptions, Extractor
from src.extractors.detect import UnsupportedType, detect_mime

logger = logging.getLogger(__name__)

# The SHA-256 of a file's bytes and the name of the extractor that read it.
CacheKey = tuple[str, str]


def _own_copy(doc: Document, filename: str | None = None) -> Document:
    """A document no other holder shares: its own id, block list and metadata.

    Blocks and the source are frozen, so the copy shares them safely.
    """
    source = doc.source
    if filename:
        source = source.model_copy(update={"filename": filename})
    return doc.model_copy(
        update={
            "id": uuid4(),
            "source": source,
            "blocks": list(doc.blocks),
            "metadata": dict(doc.metadata),
        }
    )


class ExtractionCache:
    """The documents of the last `size` files extracted; 0 keeps none."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._documents: OrderedDict[CacheKey, Document] = OrderedDict()

    def get(self, key: CacheKey, filename: str | None) -> Document | None:
        """A copy of the cached document, named after `filename` when given."""
        doc = self._documents.get(key)
        if doc is None:
            return None
        self._documents.move_to_end(key)
        return _own_copy(doc, filename)

    def put(self, key: CacheKey, doc: Document) -> None:
        if self.size <= 0:
            return
        self._documents[key] = _own_copy(doc)
        self._documents.move_to_end(key)
        while len(self._documents) > self.size:
            self._documents.popitem(last=False)


EXTRACTIONS = ExtractionCache(settings.extraction_cache_size)


@dataclass(frozen=True)
class Limits:
    timeout_seconds: float
    memory_bytes: int


def settings_limits() -> Limits:
    return Limits(
        timeout_seconds=settings.extraction_timeout_seconds,
        memory_bytes=settings.extraction_memory_mb * 1024 * 1024,
    )


# Each child is a fresh interpreter (`spawn`): it inherits neither the API's
# threads nor its state, and imports the extractor's modules itself.
_children = multiprocessing.get_context("spawn")


class _NoNetworkSocket(socket.socket):
    """A socket class that refuses the internet families inside the child."""

    def __init__(self, family: Any = -1, *args: Any, **kwargs: Any) -> None:
        if family in (-1, socket.AF_INET, socket.AF_INET6):
            raise OSError("Network access is disabled during extraction")
        super().__init__(family, *args, **kwargs)


def _confine(limits: Limits) -> None:
    """Limit the child's memory and CPU time, and refuse it Python sockets.

    The socket refusal is defence in depth, at the Python level only: C code
    and name lookups are not stopped. The deployment isolates the network.
    """
    cpu = math.ceil(limits.timeout_seconds) + 1
    for limit, value in (
        (resource.RLIMIT_AS, limits.memory_bytes),
        (resource.RLIMIT_CPU, cpu),
    ):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            # macOS refuses some limits; Linux, where the image runs, has them.
            logger.debug("Extraction limit %s not applied", limit)
    socket.socket = _NoNetworkSocket  # type: ignore[misc]


class _ChildReport(BaseModel):
    """What the child sends back, as JSON: the parent never unpickles it.

    The child parses hostile files, so its bytes are validated like any
    other untrusted input.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["document", "refused", "failed"]
    document: Document | None = None
    # A refusal's message, written by the extractor for the caller.
    reason: Annotated[str, Field(max_length=500)] | None = None
    # The type of a parser's exception, never its message.
    error_type: Annotated[str, Field(pattern=r"^\w{1,100}$")] | None = None


def _extract_in_child(
    conn: Connection,
    extractor: Extractor,
    data: bytes,
    filename: str | None,
    limits: Limits,
) -> None:
    """The child's work: extract, send the document or the failure, exit."""
    try:
        _confine(limits)
        doc = asyncio.run(
            extractor.extract(io.BytesIO(data), ExtractOptions(filename=filename))
        )
        report = _ChildReport(kind="document", document=doc)
    except ExtractionError as error:
        report = _ChildReport(kind="refused", reason=str(error)[:500])
    except BaseException as error:  # noqa: BLE001 - a parser failure, sent by type
        report = _ChildReport(kind="failed", error_type=type(error).__name__)
    try:
        conn.send_bytes(report.model_dump_json().encode())
    finally:
        conn.close()


def _wait(conn: Connection, limits: Limits) -> _ChildReport | str:
    """The child's report, or why there is none: "timeout" or "no report".

    Owns `conn` and closes it, so a cancelled caller never closes it under a
    read. A report past the memory limit, cut off or invalid is "no report".
    """
    try:
        if not conn.poll(limits.timeout_seconds):
            return "timeout"
        raw = conn.recv_bytes(maxlength=limits.memory_bytes)
        return _ChildReport.model_validate_json(raw)
    except (EOFError, OSError, ValidationError):
        return "no report"
    finally:
        conn.close()


async def run_isolated(
    extractor: Extractor, data: bytes, filename: str | None, limits: Limits
) -> Document:
    """`extractor` reads `data` in a child process under `limits`.

    Raises ExtractionError when the extractor refuses the file, fails, dies,
    runs past a limit or past the timeout. Only a refusal keeps its message:
    a parser's own error may quote the file.
    """
    receiver, sender = _children.Pipe(duplex=False)
    child = _children.Process(
        target=_extract_in_child,
        args=(sender, extractor, data, filename, limits),
        daemon=True,
    )
    child.start()
    sender.close()
    try:
        report = await asyncio.to_thread(_wait, receiver, limits)
    finally:
        if child.is_alive():
            child.kill()
        await asyncio.to_thread(child.join)
    match report:
        case _ChildReport(kind="document", document=Document() as doc):
            return doc
        case _ChildReport(kind="refused", reason=str() as reason):
            logger.info("Extractor %s refused the file: %s", extractor.name, reason)
            raise ExtractionError(reason)
        case "timeout":
            failure = f"timed out after {limits.timeout_seconds:g} s"
            detail = "The file took too long to read"
        case _ChildReport(kind="failed", error_type=str() as kind):
            failure, detail = f"raised {kind}", "The file could not be read"
        case _:
            failure = f"ended with exit code {child.exitcode} and no report"
            detail = "The file could not be read"
    logger.warning("Extractor %s %s", extractor.name, failure)
    raise ExtractionError(detail)


# How an extraction is run: isolated, or in this process (tests that count).
RunExtractor = Callable[[Extractor, bytes, str | None], Awaitable[Document]]


async def run_with_settings(
    extractor: Extractor, data: bytes, filename: str | None
) -> Document:
    return await run_isolated(extractor, data, filename, settings_limits())


def extractor_of(
    data: bytes, filename: str | None, registry: Registry = PLUGINS
) -> tuple[str, Extractor]:
    """The type of a file, and the registered extractor that reads it.

    Raises TypeMismatch when the file's extension names another type than its
    content, and UnsupportedType when no registered extractor reads its type.
    """
    mime = detect_mime(data, filename)
    try:
        return mime, registry.extractor_for(mime)
    except UnknownPlugin:
        raise UnsupportedType(f"No extractor reads {mime}") from None


async def extract_file(
    data: bytes,
    filename: str | None,
    *,
    registry: Registry = PLUGINS,
    cache: ExtractionCache = EXTRACTIONS,
    run: RunExtractor = run_with_settings,
) -> Document:
    """The document of an uploaded file, read by the extractor of its type.

    Raises TypeMismatch when the file's extension names another type than its
    content, UnsupportedType when no registered extractor reads its type, and
    ExtractionError when the extractor cannot read it.
    """
    mime, extractor = extractor_of(data, filename, registry)
    key = (hashlib.sha256(data).hexdigest(), extractor.name)
    if (cached := cache.get(key, filename)) is not None:
        logger.info(
            "Extraction of a %s of %d bytes served from the cache", mime, len(data)
        )
        return cached
    try:
        doc = await run(extractor, data, filename)
    except ExtractionError:
        logger.warning("Extraction of a %s of %d bytes failed", mime, len(data))
        raise
    logger.info(
        "Extracted a %s of %d bytes into %d blocks", mime, len(data), len(doc.blocks)
    )
    cache.put(key, doc)
    return doc
