"""Check the summaries of real documents with the configured LLM (`make eval`).

Summarizes every document of evals/docs/ in the `key_points` style, in its own
language (the file name's prefix), as the `summarize` step does. A summary
fails when it is not shorter than its source, or when a point cited a page
or a section the source does not have (the step drops the citation and warns).
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path

from src.core.config import settings
from src.domain.document import SourceInfo
from src.domain.ports import ChatModel
from src.extractors.markdown import MIME_TYPE, markdown_document
from src.processors.summarize import (
    SummarizeParams,
    summarize_document,
    summary_markdown,
)
from src.services.structured import InvalidReply

DOCS_DIR = Path(__file__).parent / "docs"


@dataclass
class SummaryResult:
    name: str
    source_words: int
    summary_words: int
    failed: list[str]


async def evaluate(llm: ChatModel, docs_dir: Path = DOCS_DIR) -> list[SummaryResult]:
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
        params = SummarizeParams(
            style="key_points", language=path.name.split("-", 1)[0]
        )
        try:
            summary, warnings, _ = await summarize_document(
                llm, doc, params, settings.llm_concurrency
            )
        except InvalidReply:
            results.append(SummaryResult(path.name, 0, 0, ["invalid reply, twice"]))
            continue
        source_words = len(doc.to_markdown().split())
        summary_words = len(summary_markdown(summary).split())
        failed = [f"warning: {warning}" for warning in warnings]
        if summary_words >= source_words:
            failed.insert(0, "not shorter")
        results.append(SummaryResult(path.name, source_words, summary_words, failed))
    return results
