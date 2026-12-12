"""The `enhance` processor: the LLM rewrites the document chunk by chunk."""

from dataclasses import asdict

from pydantic import BaseModel

from src.core.config import settings
from src.domain.document import Document
from src.domain.ports import Artifact, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.markdown.chunking import estimate_chunk_tokens, split_into_chunks
from src.schemas.translate import LanguageCode
from src.services.usage import TokenUsage
from src.services.vitepress import (
    DEFAULT_LANGUAGE,
    ENHANCE_PROMPT,
    enhance_prompt,
    iter_enhance,
)


class EnhanceParams(BaseModel):
    language: LanguageCode = DEFAULT_LANGUAGE


class Enhance:
    name = "enhance"
    params_model = EnhanceParams

    def estimate_tokens(self, doc: Document, params: BaseModel) -> int:
        """The most one run on `doc` spends: each chunk's prompt and reply."""
        params = params_of(params, EnhanceParams)
        return estimate_chunk_tokens(
            split_into_chunks(doc.to_markdown()),
            lambda chunk: enhance_prompt(chunk, params.language),
        )

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, EnhanceParams)
        content = doc.to_markdown()
        warnings: list[str] = []
        usage = TokenUsage()
        model_name = settings.openai_model or "AI"
        async for event in iter_enhance(
            ctx.llm,
            content,
            model_name,
            warnings,
            usage,
            params.language,
            ctx.llm_concurrency,
        ):
            content = event.get("enhanced_content", content)
            await ctx.emit(event)
        return Artifact(
            document=markdown_document(content, doc.source),
            warnings=warnings,
            usage=asdict(usage),
            data={"prompt": ENHANCE_PROMPT.id},
        )
