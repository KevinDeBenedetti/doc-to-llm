"""Extraction of an uploaded file: its type, the allow-list, the cache by hash."""

import asyncio
import io

import pytest

from src.core.config import settings
from src.core.plugins import Registry
from src.domain.document import Block, Document, SourceInfo
from src.domain.ports import ExtractOptions
from src.extractors.detect import TypeMismatch, UnsupportedType
from src.extractors.markdown import MarkdownExtractor
from src.services.extraction import (
    ExtractionCache,
    extract_file,
    extract_markdown,
)
from tests.test_detect import PDF_BYTES, PLAIN_ZIP


class CountingExtractor:
    """Reads Markdown as one paragraph, and counts the files it reads."""

    name = "counting"
    mime_types = frozenset({"text/markdown"})

    def __init__(self):
        self.calls = 0

    async def extract(self, data, options):
        self.calls += 1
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


async def in_this_process(extractor, data, filename):
    """Run the extractor here, so the test sees what it counted."""
    return await extractor.extract(io.BytesIO(data), ExtractOptions(filename=filename))


def extract(data, filename, *extractors, cache=None):
    """Extract with a registry of `extractors` and a cache of 8 files by default."""
    registry = Registry(extractors=extractors, processors=[], exporters=[])
    cache = cache if cache is not None else ExtractionCache(size=8)
    return asyncio.run(
        extract_file(
            data, filename, registry=registry, cache=cache, run=in_this_process
        )
    )


def test_a_markdown_upload_becomes_a_document_of_its_blocks():
    doc = extract(b"# Guide\n\nSome text.", "guide.md", MarkdownExtractor())

    assert doc.source.filename == "guide.md"
    assert [(block.kind, block.text) for block in doc.blocks] == [
        ("heading", "Guide"),
        ("paragraph", "Some text."),
    ]


def test_a_markdown_upload_with_crlf_line_endings_keeps_its_blocks():
    doc = extract(
        b"# Guide\r\n\r\nSome text.\r\n\r\n- one\r\n- two\r\n",
        "guide.md",
        MarkdownExtractor(),
    )

    assert [(block.kind, block.text) for block in doc.blocks] == [
        ("heading", "Guide"),
        ("paragraph", "Some text."),
        ("list", "- one\n- two"),
    ]


def test_a_type_no_extractor_reads_is_refused():
    with pytest.raises(UnsupportedType, match="application/pdf"):
        extract(PDF_BYTES, "report.pdf", MarkdownExtractor())


def test_a_file_named_as_another_type_is_refused_before_any_extractor():
    extractor = CountingExtractor()
    with pytest.raises(TypeMismatch):
        extract(PLAIN_ZIP, "notes.md", extractor)
    assert extractor.calls == 0


def test_the_same_bytes_are_extracted_once():
    extractor, cache = CountingExtractor(), ExtractionCache(size=8)
    first = extract(b"Same text", "a.md", extractor, cache=cache)

    second = extract(b"Same text", "a.md", extractor, cache=cache)

    assert extractor.calls == 1
    assert second.blocks == first.blocks
    # Each caller gets its own document.
    assert second.id != first.id


def test_the_same_bytes_under_another_name_keep_that_name():
    extractor, cache = CountingExtractor(), ExtractionCache(size=8)
    extract(b"Same text", "draft.md", extractor, cache=cache)

    again = extract(b"Same text", "final.md", extractor, cache=cache)

    assert extractor.calls == 1
    assert again.source.filename == "final.md"


def test_a_change_to_a_returned_document_does_not_reach_the_cache():
    extractor, cache = CountingExtractor(), ExtractionCache(size=8)
    first = extract(b"Kept text", "a.md", extractor, cache=cache)
    first.blocks.append(Block(kind="paragraph", text="added by a caller"))
    first.metadata["title"] = "changed"

    again = extract(b"Kept text", "a.md", extractor, cache=cache)

    assert [block.text for block in again.blocks] == ["Kept text"]
    assert again.metadata == {}


def test_the_cache_keeps_the_most_recent_files_only():
    extractor, cache = CountingExtractor(), ExtractionCache(size=1)
    extract(b"First", "a.md", extractor, cache=cache)
    extract(b"Second", "b.md", extractor, cache=cache)

    extract(b"First", "a.md", extractor, cache=cache)

    assert extractor.calls == 3


def test_a_cache_of_size_zero_keeps_nothing():
    extractor, cache = CountingExtractor(), ExtractionCache(size=0)
    extract(b"Text", "a.md", extractor, cache=cache)

    extract(b"Text", "a.md", extractor, cache=cache)

    assert extractor.calls == 2


async def no_child(extractor, data, filename):
    raise AssertionError(f"{extractor.name} started a child process")


def test_markdown_is_read_without_a_child_process_nor_a_copy_in_the_cache():
    cache = ExtractionCache(size=8)

    doc = asyncio.run(extract_file(b"# Guide", "a.md", cache=cache, run=no_child))

    assert [block.text for block in doc.blocks] == ["Guide"]
    assert len(cache) == 0


def test_markdown_past_the_content_limit_is_read_in_a_child_process(monkeypatch):
    monkeypatch.setattr(settings, "max_content_chars", 10)

    asyncio.run(extract_file("é".encode() * 10, "a.md", run=no_child))
    with pytest.raises(AssertionError, match="markdown started a child"):
        asyncio.run(extract_file(b"x" * 11, "a.md", run=no_child))


def test_another_type_is_read_in_a_child_process():
    with pytest.raises(AssertionError, match="pdf started a child"):
        asyncio.run(extract_file(PDF_BYTES, "a.pdf", run=no_child))


@pytest.mark.parametrize("content", ["<html>", "%PDF-1.7", "a\x00b"])
def test_text_given_as_markdown_is_never_taken_for_another_type(content):
    doc = asyncio.run(extract_markdown(content))

    assert doc.source.mime == "text/markdown"
    assert doc.source.filename == "document.md"
    assert "".join(block.text for block in doc.blocks) == content
