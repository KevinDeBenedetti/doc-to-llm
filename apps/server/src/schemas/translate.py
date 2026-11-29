from typing import Annotated

from pydantic import BaseModel, Field

from src.schemas.content import BoundedContent
from src.schemas.usage import Usage

# A BCP 47 language code, kept short: a language ("fr", "fil") and an optional
# region ("pt-BR"). Free text would reach the prompt as instructions.
LANGUAGE_CODE_PATTERN = r"^[a-z]{2,3}(-[A-Z]{2})?$"
LanguageCode = Annotated[
    str,
    Field(pattern=LANGUAGE_CODE_PATTERN, examples=["fr", "en", "pt-BR"]),
]


class TranslateRequest(BaseModel):
    content: BoundedContent = Field(..., description="Markdown content to translate")
    source_language: LanguageCode = Field(..., description="Source language code")
    target_language: LanguageCode = Field(..., description="Target language code")
    model_name: str | None = Field(
        default=None, description="Model to use; defaults to OPENAI_MODEL"
    )


class TranslateResponse(BaseModel):
    translated_content: str
    source_language: str
    target_language: str
    model_used: str
    warnings: list[str] = []
    usage: Usage = Usage()
    prompt: str
