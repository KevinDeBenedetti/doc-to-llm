"""An extractor run in a child process started for its file (#123).

The child is under a memory and CPU limit, without Python sockets, and killed
at a wall-clock timeout: a parser that crashes, hangs or eats memory fails that
one file.

The child imports this module and its extractor's, so what this module imports
is paid at every file: it stays free of the plugin registry and the LLM SDK
(an import contract checks it).
"""

import asyncio
import io
import logging
import math
import multiprocessing
import resource
import socket
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.domain.document import Document
from src.domain.ports import ExtractionError, ExtractOptions, Extractor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Limits:
    timeout_seconds: float
    memory_bytes: int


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
