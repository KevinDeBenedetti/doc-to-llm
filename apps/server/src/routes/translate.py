import logging
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Form
from pydantic import ValidationError

from src.core.config import settings
from src.core.errors import ApiError
from src.core.plugins import PLUGINS
from src.domain.pipeline import PipelineSpec
from src.markdown.chunking import split_into_chunks
from src.routes.deps import LLMService
from src.routes.errors import api_error_of
from src.routes.limits import refuse_over_chunk_cap
from src.routes.uploads import TextUpload, read_text_upload
from src.schemas.translate import (
    LANGUAGE_CODE_PATTERN,
    MODEL_NAME_DESCRIPTION,
    TranslateRequest,
    TranslateResponse,
)
from src.schemas.usage import Usage
from src.services.pipeline import markdown_document
from src.services.runner import limits_from_settings, run_pipeline
from src.services.translate import TRANSLATE_PROMPT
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
    model = translation_req.model_name or settings.openai_model
    if not model:
        raise ApiError(
            400,
            "model_required",
            "model_name is required when neither OPENAI_MODEL nor OPENAI_LLM_MODEL"
            " is set",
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
                        "model_name": model,
                    },
                }
            ],
            "exports": ["vitepress"],
        }
    )
    try:
        # The translate step's params hold the only list of allowed models.
        PLUGINS.resolve(spec)
    except ValidationError as error:
        raise ApiError(400, "model_not_allowed", _first_problem(error)) from None

    logger.info("Translating %s (%d characters)", upload.filename, len(upload.content))
    doc = await markdown_document(translation_req.content, upload.filename)
    try:
        result = await run_pipeline(doc, spec, service, limits=limits_from_settings())
    except Exception as error:
        answer = api_error_of(
            error, code="translation_failed", detail="Translation failed"
        )
        if answer.status_code == 500:
            logger.exception("Translation failed")
        else:
            logger.warning("Translation failed: %s", answer.code, exc_info=error)
        raise answer from error
    artifact = result.artifact
    [export] = result.exports

    return TranslateResponse(
        translated_content=export.body.decode("utf-8"),
        source_language=translation_req.source_language,
        target_language=translation_req.target_language,
        model_used=model,
        warnings=artifact.warnings,
        usage=Usage(**asdict(TokenUsage.from_counts(artifact.usage))),
        prompt=artifact.data.get("prompt", TRANSLATE_PROMPT.id),
    )


def _first_problem(error: ValidationError) -> str:
    """The message of the first param the translate step refused."""
    message = str(error.errors()[0]["msg"])
    return message.removeprefix("Value error, ")
