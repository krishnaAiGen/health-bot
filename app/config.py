"""Application settings loaded from environment / .env (pydantic-settings)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_JWT_SECRETS = {"", "change-me"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: Literal["dev", "staging", "prod", "test"] = "dev"

    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://hospital:hospital@localhost:5433/hospital"
    )
    redis_url: SecretStr = SecretStr("redis://localhost:6380/0")

    # LLM (provider-agnostic; model names come only from here)
    llm_provider: str = "openrouter"
    openrouter_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_small_model: str = ""
    embedding_model: str = ""
    embedding_dim: int = 1536

    # WhatsApp Cloud API
    wa_app_secret: SecretStr = SecretStr("")
    wa_verify_token: SecretStr = SecretStr("")
    wa_access_token: SecretStr = SecretStr("")
    wa_api_version: str = "v21.0"

    # Security
    encryption_key: SecretStr = SecretStr("")
    jwt_secret: SecretStr = SecretStr("change-me")

    langsmith_api_key: SecretStr = SecretStr("")

    # Tunables
    slot_hold_ttl_s: int = Field(default=120, ge=1)
    offer_hold_ttl_s: int = Field(default=600, ge=1)
    max_agent_steps: int = Field(default=6, ge=1)

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def is_deployed(self) -> bool:
        return self.env in ("staging", "prod")

    @model_validator(mode="after")
    def _fail_closed_outside_dev(self) -> Settings:
        """A deployed process must never silently run with placeholder secrets."""
        if not self.is_deployed:
            return self
        problems: list[str] = []
        if self.jwt_secret.get_secret_value() in INSECURE_JWT_SECRETS:
            problems.append("JWT_SECRET must be set to a strong value")
        if not self.encryption_key.get_secret_value():
            problems.append("ENCRYPTION_KEY must be set")
        if problems:
            raise ValueError(f"insecure configuration for ENV={self.env}: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
