"""Extraction of an uploaded file into a Document (#85).

The type comes from the bytes (`src/extractors/detect.py`), and only the types
a registered extractor reads get through.

An extractor runs in a child process started for its file (#123, see
`src/services/isolation.py`), and each file is extracted once: the documents
are cached by the SHA-256 of the bytes and the extractor's name. Markdown of at
most MAX_CONTENT_CHARS is the exception: our own parser reads it in this
process, and nothing is cached.
"""

import asyncio
import hashlib
import io
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from uuid import uuid4

from src.core.config import settings
from src.core.plugins import PLUGINS, Registry, UnknownPlugin
from src.domain.document import Document
from src.domain.ports import ExtractionError, ExtractOptions, Extractor
from src.extractors.detect import MARKDOWN, UnsupportedType, detect_mime
from src.extractors.markdown import MarkdownExtractor
from src.services.isolation import Limits, run_isolated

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

    def __len__(self) -> int:
        return len(self._documents)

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


def settings_limits() -> Limits:
    return Limits(
        timeout_seconds=settings.extraction_timeout_seconds,
        memory_bytes=settings.extraction_memory_mb * 1024 * 1024,
    )


# How an extraction is run: isolated, or in this process (tests that count).
RunExtractor = Callable[[Extractor, bytes, str | None], Awaitable[Document]]


async def run_with_settings(
    extractor: Extractor, data: bytes, filename: str | None
) -> Document:
    return await run_isolated(extractor, data, filename, settings_limits())


# The extractors that need no isolation: this repository's own code, in Python,
# with no parser underneath that could crash. A child would add 0.1 s to each
# request of the Markdown routes.
IN_PROCESS = frozenset({MarkdownExtractor.name})


def _reads_here(extractor: Extractor, data: bytes) -> bool:
    """Whether this process may read `data`: past the size limit, a child does."""
    if extractor.name not in IN_PROCESS:
        return False
    return len(data.decode("utf-8", errors="replace")) <= settings.max_content_chars


async def _read_here(
    extractor: Extractor, data: bytes, filename: str | None
) -> Document:
    """`extractor` reads `data` in a thread: a large file does not hold the loop."""
    options = ExtractOptions(filename=filename)
    return await asyncio.to_thread(
        lambda: asyncio.run(extractor.extract(io.BytesIO(data), options))
    )


async def extract_markdown(content: str, filename: str = "document.md") -> Document:
    """The document of `content`, Markdown by contract: its type is not guessed."""
    extractor = PLUGINS.extractor_for(MARKDOWN)
    return await _read_here(extractor, content.encode("utf-8"), filename)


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
    if _reads_here(extractor, data):
        return await _read_here(extractor, data, filename)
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
