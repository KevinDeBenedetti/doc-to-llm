from typing import Any

from fastapi import APIRouter

from src.routes.deps import LLMService

router = APIRouter()


@router.get(
    "/health",
    summary="Check OpenAI Service Health",
    description="Returns the health status of the OpenAI service to ensure it is operational.",
)
async def get_openai_health(service: LLMService) -> dict[str, Any]:
    return await service.health_check()


@router.get(
    "/models",
    summary="Get Available OpenAI Models",
    description="Returns a list of available OpenAI models that can be used for requests.",
)
async def get_openai_models(service: LLMService) -> list[dict[str, Any]]:
    return await service.get_models()
