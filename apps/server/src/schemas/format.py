from pydantic import BaseModel

from src.schemas.content import BoundedContent
from src.schemas.translate import LanguageCode
from src.schemas.usage import Usage


class DocumentRequest(BaseModel):
    content: BoundedContent
    enhance: bool = True
    clean: bool = True
    language: LanguageCode = "fr"


class DocumentResponse(BaseModel):
    formatted_content: str
    summary: str
    word_count: int
    sections: list[str]
    warnings: list[str] = []
    usage: Usage = Usage()
    prompt: str | None = None
