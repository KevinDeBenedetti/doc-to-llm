from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    # An empty variable (OPENAI_BASE_URL= in .env) counts as unset.
    model_config = SettingsConfigDict(env_ignore_empty=True)

    app_name: str = "doc-to-llm"
    env: Literal["dev", "prod"] = "dev"
    # Keys accepted in X-API-Key, comma-separated in API_KEYS. With none, every
    # protected route answers 401. Declared after `env`, which its check reads.
    api_keys: Annotated[list[SecretStr], NoDecode] = Field(
        default=[], validate_default=True
    )
    # Browser origins allowed to call the API, comma-separated in CORS_ORIGINS.
    # Empty turns CORS off; "*" is refused.
    cors_origins: Annotated[list[str], NoDecode] = []
    # Read with get_secret_value() only where an LLM client is built.
    openai_api_key: SecretStr
    openai_base_url: str | None = None
    # Read from OPENAI_MODEL, else from OPENAI_LLM_MODEL. The alias sits in
    # Annotated, not in a Field default, so the mypy plugin still checks the
    # keywords of Settings(...).
    openai_model: Annotated[
        str | None,
        Field(validation_alias=AliasChoices("openai_model", "openai_llm_model")),
    ] = None
    # Models a request may pick in `model_name`, comma-separated in
    # ALLOWED_MODELS, on top of the configured model, which is always allowed.
    allowed_models: Annotated[list[str], NoDecode] = []
    # Bound on each LLM call, in seconds, and retries after a failed one: the
    # SDK default of 600 s could hold every worker on a slow provider.
    llm_timeout_seconds: float = 60
    llm_max_retries: int = 2
    # LLM calls one request runs at once, for the chunks of a document.
    llm_concurrency: int = 4
    log_file: str | None = None
    # Largest upload read, in bytes, and largest document accepted, in characters.
    max_upload_bytes: int = 10 * 1024 * 1024
    max_content_chars: int = 200_000
    # Most pieces one request may send to the LLM: cost grows with each one.
    max_chunks_per_request: int = 50
    # Requests per minute and per API key on the LLM routes; 0 turns it off.
    rate_limit_per_minute: int = 10

    @field_validator("api_keys", "cors_origins", "allowed_models", mode="before")
    @classmethod
    def split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("cors_origins")
    @classmethod
    def refuse_wildcard_origin(cls, value: list[str]) -> list[str]:
        if "*" in value:
            raise ValueError("CORS_ORIGINS must list origins, not '*'")
        return value

    # A field check, not a model one: its error then shows only this field's
    # value, never the whole input with OPENAI_API_KEY.
    @field_validator("api_keys")
    @classmethod
    def require_api_keys_in_prod(
        cls, value: list[SecretStr], info: ValidationInfo
    ) -> list[SecretStr]:
        if info.data.get("env") == "prod" and not value:
            raise ValueError("API_KEYS must be set when ENV=prod")
        return value


settings = Settings()
