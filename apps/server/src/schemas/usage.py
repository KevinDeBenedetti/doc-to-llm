from pydantic import BaseModel


class Usage(BaseModel):
    """Tokens the request spent, summed over its LLM calls."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
