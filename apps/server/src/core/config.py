import tempfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class LlmPrice(BaseModel):
    """A model's price of a million prompt and of a million completion tokens."""

    model_config = ConfigDict(extra="forbid")

    prompt: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    completion: Annotated[float, Field(ge=0, allow_inf_nan=False)]

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (
            prompt_tokens * self.prompt + completion_tokens * self.completion
        ) / 1_000_000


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
    # Requests per minute and per API key on the LLM routes; 0 turns it off.
    rate_limit_per_minute: int = 10
    # Documents of the last files extracted, kept in memory by file hash so the
    # same file is read once; 0 turns the cache off.
    extraction_cache_size: int = 32
    # Each extraction runs in a child process (#123): killed past this many
    # seconds, and refused memory past this many MiB of address space.
    # The timeout includes the child's start (about a second); the memory, its
    # interpreter (a few hundred MiB of address space).
    extraction_timeout_seconds: Annotated[float, Field(ge=5, le=600)] = 30.0
    extraction_memory_mb: Annotated[int, Field(ge=512)] = 1024
    # A longer PDF is refused before its pages are read (#124).
    max_pdf_pages: Annotated[int, Field(ge=1)] = 500
    # A ZIP-based file (DOCX, PPTX, XLSX) is refused past these (#125).
    max_archive_entries: Annotated[int, Field(ge=1)] = 1000
    max_uncompressed_bytes: Annotated[int, Field(ge=1)] = 100 * 1024 * 1024
    # Cells of a spreadsheet's sheet read before it is cut (#126).
    max_sheet_cells: Annotated[int, Field(ge=1)] = 20_000
    # Uploaded documents, job outputs and the job database (SQLite). The
    # default, under the temp directory, goes with the container: mount a
    # volume and point DATA_DIR at it to keep them. /app is read-only there.
    data_dir: str = str(Path(tempfile.gettempdir()) / "doc-to-llm")
    # Jobs one process runs at once; the others wait their turn.
    job_concurrency: int = 2
    # Runs a job may be claimed for: a run cut by a restart and a retry after
    # an unavailable provider each count one (#130).
    job_max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    # Documents, finished jobs and their outputs are deleted past it (#132).
    retention_days: Annotated[int, Field(ge=1)] = 7
    # Tokens one run of a pipeline's LLM steps may spend, a request's or a job
    # attempt's, estimated before the first call, retries excluded (#131).
    # JOB_MAX_TOKENS, its name when it bounded jobs only, is read too.
    max_run_tokens: Annotated[
        int,
        Field(ge=1, validation_alias=AliasChoices("max_run_tokens", "job_max_tokens")),
    ] = 500_000
    # Per model, as JSON: {"<model>": {"prompt": 2.5, "completion": 10}}, the
    # price of a million tokens. A priced model's calls count a cost metric;
    # without a price, none is reported (#142).
    llm_prices: dict[str, LlmPrice] = {}

    @property
    def selectable_models(self) -> set[str]:
        """Models a request may pick: ALLOWED_MODELS and the configured model."""
        return {model for model in (self.openai_model, *self.allowed_models) if model}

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
