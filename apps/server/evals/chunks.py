"""Check that chunking cuts no code fence, without an LLM.

Chunks every document of evals/docs/ as the `chunk` processor does, at several
sizes. Unlike `make eval` it reads no `.env`; the settings only want a key,
any key: `OPENAI_API_KEY=unused uv run python -m evals.chunks` in apps/server.
`make test` runs it too. A chunk holding an odd number of fence lines cut a
code block. Exits 1 when a check fails.
"""

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path

from evals.run import DOCS_DIR, FENCE
from src.domain.document import SourceInfo
from src.extractors.markdown import MIME_TYPE, markdown_document
from src.processors.chunk import chunk_document
from src.services.vitepress import CHUNK_SIZE

# The smallest size a step may ask for, a small one, and the default.
SIZES = (100, 300, CHUNK_SIZE)


@dataclass
class ChunkResult:
    name: str
    max_chars: int
    chunks: int
    fences: int
    # The chunks holding an odd number of fence lines.
    cut: list[int]


def fence_lines(text: str) -> int:
    """Fence lines at any indentation, as `fences_kept` counts them."""
    return sum(1 for line in text.split("\n") if FENCE.match(line))


def evaluate(
    docs_dir: Path = DOCS_DIR, sizes: tuple[int, ...] = SIZES
) -> list[ChunkResult]:
    results = []
    for path in sorted(docs_dir.glob("*.md")):
        raw = path.read_bytes()
        source = SourceInfo(
            filename=path.name,
            mime=MIME_TYPE,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        doc = markdown_document(raw.decode(), source)
        for size in sizes:
            chunks, _ = chunk_document(doc, size)
            cut = [chunk["index"] for chunk in chunks if fence_lines(chunk["text"]) % 2]
            results.append(
                ChunkResult(
                    path.name, size, len(chunks), fence_lines(doc.to_markdown()), cut
                )
            )
    return results


def main() -> int:
    results = evaluate()
    for result in results:
        print(
            f"{'FAIL' if result.cut else 'ok  '} {result.name} "
            f"max_chars={result.max_chars}: {result.chunks} chunks, "
            f"{result.fences} fence lines"
            + (f", cut in chunks {result.cut}" if result.cut else "")
        )
    return 1 if any(result.cut for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
