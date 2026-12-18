from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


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
    anthropic_vision_model: str
    anthropic_api_version: str = "2023-06-01"


@lru_cache
def get_settings() -> Settings:
    return Settings()
