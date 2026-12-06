import logging
from collections.abc import Awaitable, Iterable
from typing import Any

import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam

from src.core.config import settings

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """The LLM provider refused or failed the call (a 502 for callers).

    The message is ours; the provider's own text stays in `__cause__`, which
    is logged and never sent to a caller.
    """


class ProviderUnavailable(ProviderError):
    """The LLM provider could not be reached or is down (a 503 for callers)."""


# SDK errors that mean "try again later" rather than "this call is wrong".
UNAVAILABLE_ERRORS = (
    openai.APIConnectionError,  # includes APITimeoutError
    openai.InternalServerError,
    openai.RateLimitError,
)


def is_systemic(error: Exception) -> bool:
    """A provider error every call would hit too: a wrong key, an unknown model.

    Unlike ProviderUnavailable (timeouts, 429, 5xx after the SDK's retries),
    retrying another chunk cannot help.
    """
    return isinstance(error, ProviderError) and not isinstance(
        error, ProviderUnavailable
    )


async def call_provider[T](what: str, call: Awaitable[T]) -> T:
    """Await an SDK call, turning its errors into ProviderError."""
    try:
        return await call
    except UNAVAILABLE_ERRORS as e:
        raise ProviderUnavailable(f"{what}: provider unavailable") from e
    except openai.OpenAIError as e:
        raise ProviderError(f"{what}: provider error") from e


HEALTH_CHECK_TIMEOUT_SECONDS = 3.0


class OpenAIService:
    def __init__(self) -> None:
        self.config = settings
        self.base_url = self.config.openai_base_url
        self.model = self.config.openai_model

        self.client = AsyncOpenAI(
            api_key=self.config.openai_api_key.get_secret_value(),
            base_url=self.base_url,
            timeout=self.config.llm_timeout_seconds,
            max_retries=self.config.llm_max_retries,
        )

    async def aclose(self) -> None:
        """Close the HTTP connection pool of the client."""
        await self.client.close()

    def require_model(self) -> str:
        """The model of the completions, which they cannot do without.

        It comes from OPENAI_MODEL, else from OPENAI_LLM_MODEL.
        """
        if not self.model:
            raise ProviderError("Neither OPENAI_MODEL nor OPENAI_LLM_MODEL is set")
        return self.model

    async def health_check(self) -> dict[str, Any]:
        """Report whether the provider answers, and nothing about where it is."""
        try:
            # One short attempt: a readiness probe must answer within its own
            # timeout, so the retries and long deadline of real calls are off.
            quick = self.client.with_options(
                max_retries=0, timeout=HEALTH_CHECK_TIMEOUT_SECONDS
            )
            response = await call_provider("Health check", quick.models.list())
        except ProviderError:
            logger.warning("LLM provider unhealthy", exc_info=True)
            return {"status": "unhealthy"}
        return {"status": "healthy", "models_available": len(response.data or [])}

    async def get_models(self) -> list[dict[str, Any]]:
        """List the models the provider offers."""
        response = await call_provider("List models", self.client.models.list())
        return [
            {
                "id": model.id,
                "object": model.object,
                "created": model.created,
                "owned_by": model.owned_by,
            }
            for model in response.data
        ]

    async def chat_completion(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        model: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Create a chat completion with `model`, or else the configured model."""
        response = await call_provider(
            "Chat completion",
            self.client.chat.completions.create(
                model=model or self.require_model(), messages=messages, **kwargs
            ),
        )
        return response.model_dump()
