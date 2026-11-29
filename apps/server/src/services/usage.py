import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class TokenUsage:
    """Tokens one request spent, summed over its LLM calls."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def add(self, prompt: int | None, completion: int | None) -> None:
        """Count one call; a provider that reports nothing counts as zero."""
        self.prompt_tokens += prompt or 0
        self.completion_tokens += completion or 0
        self.total_tokens = self.prompt_tokens + self.completion_tokens

    def log(self, what: str, calls: int, prompt: str) -> None:
        logger.info(
            "%s used %d prompt + %d completion tokens over %d LLM calls",
            what,
            self.prompt_tokens,
            self.completion_tokens,
            calls,
            extra={
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "llm_calls": calls,
                "prompt": prompt,
            },
        )
