import json
import logging
from collections.abc import AsyncGenerator
from dataclasses import asdict
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import StreamingResponse

from src.core.errors import ApiError
from src.domain.document import Document
from src.routes.deps import LLMService
from src.routes.errors import api_error_of
from src.routes.uploads import read_markdown_document
from src.schemas.format import DocumentRequest, DocumentResponse
from src.schemas.translate import LANGUAGE_CODE_PATTERN
from src.services.extraction import extract_markdown
from src.services.openai import OpenAIService
from src.services.pipeline import (
    FormatResult,
    check_format_limits,
    format_document,
    iter_format_document,
)
from src.services.runner import RunFailed

router = APIRouter()

# Language of the document, and of the enhanced output (BCP 47 code).
Language = Annotated[
    str, Query(pattern=LANGUAGE_CODE_PATTERN, description="BCP 47 code, e.g. fr")
]

logger = logging.getLogger(__name__)


async def run_pipeline(
    service: OpenAIService, doc: Document, clean: bool, enhance: bool, language: str
) -> FormatResult:
    try:
        return await format_document(service, doc, clean, enhance, language)
    except Exception as error:
        logger.exception("Formatting failed")
        raise _answer(error) from error


async def stream_pipeline(
    service: OpenAIService, doc: Document, clean: bool, enhance: bool, language: str
) -> StreamingResponse:
    # Checked here, before the response starts: a 413 is still possible.
    try:
        check_format_limits(doc, clean, enhance, language)
    except RunFailed as error:
        raise _answer(error) from None

    async def generate() -> AsyncGenerator[str]:
        try:
            async for event in iter_format_document(
                service, doc, clean, enhance, language
            ):
                yield json.dumps(event) + "\n"
        except Exception as error:
            # The response has started: report the failure as the last event.
            logger.exception("Streaming formatting failed")
            answer = _answer(error)
            event = {"status": "error", "code": answer.code, "message": answer.detail}
            yield json.dumps(event) + "\n"

    return StreamingResponse(
        generate(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


def _answer(error: Exception) -> ApiError:
    """The run's failure code, or `formatting_failed` when no rule names it."""
    return api_error_of(error, code="formatting_failed", detail="Formatting failed")


def markdown_response(result: FormatResult, filename: str) -> Response:
    return Response(
        content=result.formatted_content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
            "X-Format-Warnings": str(len(result.warnings)),
        },
    )


@router.post(
    "/doc",
    summary="Format VitePress Markdown Documentation with AI",
    description="Nettoie et améliore la documentation markdown VitePress avec AI",
)
async def format_doc(
    doc: Annotated[Document, Depends(read_markdown_document)],
    service: LLMService,
    enhance: bool = True,
    clean: bool = True,
    language: Language = "fr",
) -> DocumentResponse:
    result = await run_pipeline(service, doc, clean, enhance, language)
    return DocumentResponse(**asdict(result))


@router.post(
    "/doc/text",
    summary="Format Markdown from Text Input with AI",
    description="Formate du contenu markdown fourni directement en texte avec AI",
)
async def format_doc_text(
    request: DocumentRequest, service: LLMService
) -> DocumentResponse:
    result = await run_pipeline(
        service,
        await extract_markdown(request.content),
        request.clean,
        request.enhance,
        request.language,
    )
    return DocumentResponse(**asdict(result))


@router.post(
    "/doc/stream",
    summary="Format VitePress Markdown with AI Streaming",
    description="Formate la documentation markdown VitePress avec AI et streaming en temps réel",
)
async def format_doc_stream(
    doc: Annotated[Document, Depends(read_markdown_document)],
    service: LLMService,
    enhance: bool = True,
    clean: bool = True,
    language: Language = "fr",
) -> StreamingResponse:
    return await stream_pipeline(service, doc, clean, enhance, language)


@router.post(
    "/doc/text/stream",
    summary="Format Markdown Text with AI Streaming",
    description="Formate du contenu markdown avec AI et streaming en temps réel",
)
async def format_doc_text_stream(
    request: DocumentRequest, service: LLMService
) -> StreamingResponse:
    return await stream_pipeline(
        service,
        await extract_markdown(request.content),
        request.clean,
        request.enhance,
        request.language,
    )


@router.post(
    "/doc/markdown",
    summary="Format VitePress Markdown - Content Only",
    description="Formate la documentation VitePress et renvoie uniquement le contenu markdown",
)
async def format_doc_markdown(
    doc: Annotated[Document, Depends(read_markdown_document)],
    service: LLMService,
    enhance: bool = True,
    clean: bool = True,
    language: Language = "fr",
) -> Response:
    result = await run_pipeline(service, doc, clean, enhance, language)
    return markdown_response(result, doc.source.filename)


@router.post(
    "/doc/text/markdown",
    summary="Format Markdown Text - Content Only",
    description="Formate du contenu markdown et renvoie uniquement le contenu formaté",
)
async def format_doc_text_markdown(
    request: DocumentRequest, service: LLMService
) -> Response:
    result = await run_pipeline(
        service,
        await extract_markdown(request.content),
        request.clean,
        request.enhance,
        request.language,
    )
    return markdown_response(result, "formatted.md")
