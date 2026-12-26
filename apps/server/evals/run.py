"""Check that enhancement keeps the structure of real documents: `make eval`.

`main` then checks their summaries (evals/summaries.py) and rewrites
(evals/rewrites.py), and one extraction (evals/extractions.py).

Runs every document of evals/docs/ through the enhancement prompt with the
configured LLM (OPENAI_* settings) and checks the reply's structure, which
must not depend on the wording the model picked. The file name's prefix is the
document's language: `fr-guide.md`, `en-guide.md`. Exits 1 when a check fails.
"""

import asyncio
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from evals.summaries import evaluate as evaluate_summaries
from src.markdown.structure import code_lines
from src.processors.summarize import SUMMARIZE_PROMPT
from src.services.extraction import extract_markdown
from src.services.openai import OpenAIService
from src.services.pipeline import format_document
from src.services.vitepress import ENHANCE_PROMPT, split_frontmatter

DOCS_DIR = Path(__file__).parent / "docs"

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^#{1,6} ")
CONTAINER = re.compile(r"^\s*:::")


def _count(pattern: re.Pattern[str], text: str) -> int:
    return sum(1 for line in text.split("\n") if pattern.match(line))


def _count_outside_code(pattern: re.Pattern[str], text: str) -> int:
    """Lines matching outside fenced code: a heading in an example is not one.

    A fence counts at any indentation, as in `fences_kept`: a block the model
    nests in a list stays code.
    """
    lines = text.split("\n")
    in_code = code_lines([line.lstrip() for line in lines])
    return sum(
        1
        for line, code in zip(lines, in_code, strict=True)
        if not code and pattern.match(line)
    )


def fences_kept(before: str, after: str) -> bool:
    """As many code fence lines as before, so every block is still closed."""
    return _count(FENCE, after) == _count(FENCE, before)


def frontmatter_unchanged(before: str, after: str) -> bool:
    return (
        split_frontmatter(after.split("\n"))[0]
        == split_frontmatter(before.split("\n"))[0]
    )


def sections_kept(before: str, after: str) -> bool:
    """No section added or removed: the same number of headings."""
    return _count_outside_code(HEADING, after) == _count_outside_code(HEADING, before)


def containers_kept(before: str, after: str) -> bool:
    return _count_outside_code(CONTAINER, after) == _count_outside_code(
        CONTAINER, before
    )


CHECKS: dict[str, Callable[[str, str], bool]] = {
    "fences": fences_kept,
    "frontmatter": frontmatter_unchanged,
    "sections": sections_kept,
    "containers": containers_kept,
}


@dataclass
class DocResult:
    name: str
    failed: list[str]


async def evaluate(
    service: OpenAIService, docs_dir: Path = DOCS_DIR
) -> list[DocResult]:
    """Enhance each document (no cleaning, so only the LLM changes it) and check it."""
    results = []
    for path in sorted(docs_dir.glob("*.md")):
        language = path.name.split("-", 1)[0]
        before = path.read_text()
        doc = await extract_markdown(before, path.name)
        result = await format_document(service, doc, clean=False, language=language)
        failed = [
            name
            for name, check in CHECKS.items()
            if not check(before, result.formatted_content)
        ]
        failed += [f"warning: {w}" for w in result.warnings]
        results.append(DocResult(path.name, failed))
    return results


async def main() -> int:
    # Imported here: evals.rewrites imports this module's checks.
    from evals.extractions import evaluate as evaluate_extraction
    from evals.rewrites import evaluate as evaluate_rewrites
    from src.processors.extract import EXTRACT_PROMPT
    from src.processors.rewrite import REWRITE_PROMPT

    service = OpenAIService()
    try:
        results = await evaluate(service)
        summaries = await evaluate_summaries(service)
        rewrites = await evaluate_rewrites(service)
        extraction = await evaluate_extraction(service)
    finally:
        await service.aclose()
    print(f"Prompt {ENHANCE_PROMPT.id}, {len(results)} documents")
    for result in results:
        print(
            f"{'FAIL' if result.failed else 'ok  '} {result.name} {', '.join(result.failed)}"
        )
    print(f"Prompt {SUMMARIZE_PROMPT.id}, {len(summaries)} documents")
    for summary in summaries:
        print(
            f"{'FAIL' if summary.failed else 'ok  '} {summary.name} "
            f"{summary.summary_words}/{summary.source_words} words "
            f"{', '.join(summary.failed)}"
        )
    print(f"Prompt {REWRITE_PROMPT.id}, {len(rewrites)} documents")
    for rewrite in rewrites:
        print(
            f"{'FAIL' if rewrite.failed else 'ok  '} {rewrite.name} {', '.join(rewrite.failed)}"
        )
    print(f"Prompt {EXTRACT_PROMPT.id}, 1 document")
    print(
        f"{'FAIL' if extraction.failed else 'ok  '} {extraction.name} "
        f"{extraction.value} {', '.join(extraction.failed)}"
    )
    failed = (
        any(r.failed for r in results)
        or any(s.failed for s in summaries)
        or any(r.failed for r in rewrites)
        or bool(extraction.failed)
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
