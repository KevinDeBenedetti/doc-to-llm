"""Check that rewriting keeps the structure of real documents (`make eval`).

Rewrites every document of evals/docs/ in the `plain` tone, in its own
language (the file name's prefix), as the `rewrite` step does, and runs the
enhancement's checks on the result: code fences, frontmatter and sections come
back unchanged. A chunk the step kept as its source (its warning) fails too.
"""

from dataclasses import dataclass
from pathlib import Path

from evals.run import DOCS_DIR, fences_kept, frontmatter_unchanged, sections_kept
from src.core.config import settings
from src.domain.ports import ChatModel
from src.processors.rewrite import RewriteParams, rewrite_markdown

CHECKS = {
    "fences": fences_kept,
    "frontmatter": frontmatter_unchanged,
    "sections": sections_kept,
}


@dataclass
class RewriteResult:
    name: str
    failed: list[str]


async def evaluate(llm: ChatModel, docs_dir: Path = DOCS_DIR) -> list[RewriteResult]:
    results = []
    for path in sorted(docs_dir.glob("*.md")):
        before = path.read_text()
        params = RewriteParams(tone="plain", language=path.name.split("-", 1)[0])
        after, warnings, _ = await rewrite_markdown(
            llm, before, params, settings.llm_concurrency
        )
        failed = [name for name, check in CHECKS.items() if not check(before, after)]
        failed += [f"warning: {warning}" for warning in warnings]
        results.append(RewriteResult(path.name, failed))
    return results
