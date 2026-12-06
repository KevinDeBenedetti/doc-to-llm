"""The `vitepress-format` processor: the formatting rules, without the AI."""

from pydantic import BaseModel

from src.domain.document import Document
from src.domain.ports import Artifact, RunContext, params_of
from src.extractors.markdown import markdown_document
from src.schemas.translate import LanguageCode
from src.services.vitepress import (
    DEFAULT_LANGUAGE,
    add_vitepress_utilities,
    content_preview,
    format_vitepress_markdown,
    progress_event,
)


class VitePressFormatParams(BaseModel):
    language: LanguageCode = DEFAULT_LANGUAGE


class VitePressFormat:
    name = "vitepress-format"
    params_model = VitePressFormatParams

    async def run(self, doc: Document, params: BaseModel, ctx: RunContext) -> Artifact:
        params = params_of(params, VitePressFormatParams)
        content = format_vitepress_markdown(doc.to_markdown(), params.language)
        await ctx.emit(
            progress_event(
                "vitepress_done",
                30,
                "Formatage VitePress terminé",
                content_preview=content_preview(content),
            )
        )
        content = add_vitepress_utilities(content)
        await ctx.emit(
            progress_event("utilities_done", 50, "Utilitaires VitePress ajoutés")
        )
        return Artifact(document=markdown_document(content, doc.source))
