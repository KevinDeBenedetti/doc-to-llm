import logging
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Form

from src.core.config import settings
from src.core.errors import ApiError
from src.domain.pipeline import PipelineSpec
from src.markdown.chunking import split_into_chunks
from src.routes.deps import LLMService
from src.routes.limits import refuse_over_chunk_cap
from src.routes.uploads import TextUpload, read_text_upload
from src.schemas.translate import (
    LANGUAGE_CODE_PATTERN,
    MODEL_NAME_DESCRIPTION,
    TranslateRequest,
    TranslateResponse,
)
from src.schemas.usage import Usage
from src.services.openai import ProviderError
from src.services.pipeline import export_text, run_markdown_pipeline
from src.services.translate import TRANSLATE_PROMPT, TranslateService
from src.services.usage import TokenUsage

router = APIRouter()

logger = logging.getLogger(__name__)


@router.post("/translate-file")
async def translate_file(
    upload: Annotated[TextUpload, Depends(read_text_upload)],
    service: LLMService,
    source_language: Annotated[
        str, Form(pattern=LANGUAGE_CODE_PATTERN, description="BCP 47 code, e.g. fr")
    ],
    target_language: Annotated[
        str, Form(pattern=LANGUAGE_CODE_PATTERN, description="BCP 47 code, e.g. en")
    ],
    model_name: Annotated[str | None, Form(description=MODEL_NAME_DESCRIPTION)] = None,
) -> TranslateResponse:
    translation_req = TranslateRequest(
        content=upload.content,
        source_language=source_language,
        target_language=target_language,
        model_name=model_name,
    )
    translate_service = TranslateService(
        service,
        model_name=translation_req.model_name,
        concurrency=settings.llm_concurrency,
    )
    if not translate_service.model_name:
        raise ApiError(
            400,
            "model_required",
            "model_name is required when neither OPENAI_MODEL nor OPENAI_LLM_MODEL"
            " is set",
        )
    if translate_service.model_name not in settings.selectable_models:
        raise ApiError(
            400,
            "model_not_allowed",
            f"model_name {translate_service.model_name!r} is not allowed; "
            "pick one of ALLOWED_MODELS",
        )
    refuse_over_chunk_cap(len(split_into_chunks(translation_req.content)))

    spec = PipelineSpec.model_validate(
        {
            "steps": [
                {
                    "processor": "translate",
                    "params": {
                        "source_language": translation_req.source_language,
                        "target_language": translation_req.target_language,
                        "model_name": translate_service.model_name,
                    },
                }
            ],
            "exports": ["vitepress"],
        }
    )

    logger.info("Translating %s (%d characters)", upload.filename, len(upload.content))
    try:
        artifact = await run_markdown_pipeline(
            spec, translation_req.content, service, filename=upload.filename
        )
        translated = export_text(artifact, "vitepress")
    except ProviderError:
        raise  # answered 502 / 503 by the app's handler
    except Exception as e:
        logger.exception("Translation failed")
        raise ApiError(500, "translation_failed", "Translation failed") from e

    return TranslateResponse(
        translated_content=translated,
        source_language=translation_req.source_language,
        target_language=translation_req.target_language,
        model_used=translate_service.model_name,
        warnings=artifact.warnings,
        usage=Usage(**asdict(TokenUsage.from_counts(artifact.usage))),
        prompt=artifact.data.get("prompt", TRANSLATE_PROMPT.id),
    )
