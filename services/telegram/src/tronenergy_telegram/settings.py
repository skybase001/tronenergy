from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TE_TG_", extra="ignore")
    bot_id: int = Field(gt=0)
    bot_token: SecretStr = SecretStr("")
    webhook_secret: SecretStr = SecretStr("")
    webhook_public_url: str = ""
    mode: Literal["webhook", "polling"] = "webhook"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    api_base_url: str = "http://api-service:8000"
    credentials_file: str = "/run/secrets/telegram_customers"
    invite_ttl_seconds: int = Field(default=900, gt=0)
    session_ttl_seconds: int = Field(default=900, gt=0)
    order_poll_seconds: int = Field(default=15, ge=15)
    support_username: str = "请联系邀请您的运营人员"


@lru_cache
def settings():
    return Settings()
