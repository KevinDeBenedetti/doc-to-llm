from typing import Annotated

from fastapi import Depends, Request

from src.services.openai import OpenAIService


def get_llm_service(request: Request) -> OpenAIService:
    """The one LLM client of the process, created by the app's lifespan."""
    service: OpenAIService = request.app.state.llm
    return service


LLMService = Annotated[OpenAIService, Depends(get_llm_service)]
