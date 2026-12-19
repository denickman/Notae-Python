from functools import lru_cache
from typing import Annotated, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Notae Backend"
    debug: bool = False

    # Логирование отделено от debug сознательно: debug — это log *level*
    # (показать DEBUG-записи), log_format — это *вид* (JSON vs цветной
    # текст). В dev хочется console + DEBUG, в prod — json + INFO,
    # но может понадобиться json + DEBUG локально (отладка парсинга
    # логов) — тогда флаги комбинируются независимо.
    log_format: Literal["json", "console"] = "json"
    log_level: str = "INFO"

    database_url: str
    redis_url: str = "redis://redis:6379/0"

    jwt_secret: str
    openai_api_key: str

    anthropic_api_key: str
    # Comma-separated chain of Claude Vision model IDs tried in order.
    # On HTTP 404 with error.type == "not_found_error" (model deprecated /
    # unavailable), the client falls back to the next model in the list.
    # The first entry is preferred. Example:
    #   claude-sonnet-5-5,claude-sonnet-4-5-20250929,claude-haiku-4-5-20251001
    #
    # NoDecode: pydantic-settings по умолчанию парсит env-переменную типа
    # list[str] как JSON (ожидает '["a","b"]'). У нас плоский CSV для
    # читаемости — NoDecode отключает авто-парсинг, и строка попадает в
    # наш @field_validator(mode="before") как есть.
    anthropic_vision_models: Annotated[list[str], NoDecode]
    anthropic_api_version: str = "2023-06-01"

    @field_validator("anthropic_vision_models", mode="before")
    @classmethod
    def _parse_vision_models_csv(cls, v: object) -> object:
        """
        Parse ANTHROPIC_VISION_MODELS from env as a comma-separated string
        into a list of model IDs, stripping whitespace around each entry
        and dropping empty entries. A list passed programmatically (tests,
        in-code construction) goes through the same strip/drop so both
        paths converge on the same shape.
        """
        if isinstance(v, str):
            parts = [p.strip() for p in v.split(",")]
            return [p for p in parts if p]
        if isinstance(v, list):
            return [str(p).strip() for p in v if str(p).strip()]
        return v

    @field_validator("anthropic_vision_models", mode="after")
    @classmethod
    def _require_at_least_one_model(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("ANTHROPIC_VISION_MODELS must contain at least one model ID")
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
