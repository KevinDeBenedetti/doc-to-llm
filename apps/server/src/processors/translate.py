"""The `translate` processor: the LLM translates the document chunk by chunk."""

from dataclasses import asdict

from pydantic import BaseModel

from src.domain.document import Document
from src.domain.ports import Artifact, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.schemas.translate import LanguageCode
from src.services.translate import TRANSLATE_PROMPT, TranslateService


class TranslateParams(BaseModel):
    source_language: LanguageCode
    target_language: LanguageCode
    # Defaults to the configured model (OPENAI_MODEL or OPENAI_LLM_MODEL); the
    # route checks it against ALLOWED_MODELS.
    model_name: str | None = None


class Translate:
    name = "translate"
    params_model = TranslateParams

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, TranslateParams)
        service = TranslateService(ctx.llm, model_name=params.model_name)
        result = await service.translate_markdown(
            doc.to_markdown(), params.source_language, params.target_language
        )
        return Artifact(
            document=markdown_document(result.content, doc.source),
            warnings=result.warnings,
            usage=asdict(result.usage),
            data={"prompt": TRANSLATE_PROMPT.id, "model": service.model_name},
        )
