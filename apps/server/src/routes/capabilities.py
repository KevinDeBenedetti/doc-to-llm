from fastapi import APIRouter

from src.core.plugins import PLUGINS
from src.schemas.capabilities import Capabilities

router = APIRouter()


@router.get(
    "/capabilities",
    summary="List the plugins",
    description="The extractors with the MIME types they read, the processors with the JSON Schema of their params, and the exporters with their formats.",
)
def get_capabilities() -> Capabilities:
    return Capabilities.model_validate(PLUGINS.capabilities())
