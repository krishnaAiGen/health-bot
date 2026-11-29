"""Application settings loaded from environment / .env (pydantic-settings)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_JWT_SECRETS = {"", "change-me"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Fails closed: a process with no ENV is treated as production (secret checks on, no
    # /dev/chat). Local dev sets ENV=dev in .env.
    env: Literal["dev", "staging", "prod", "test"] = "prod"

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
    # Working memory (docs/decisions.md, turn-based window): keep the last N patient turns
    # verbatim; fold older turns into the rolling summary once there are more than
    # agent_summarize_after_turns of them. The prompt also has a token ceiling.
    agent_keep_turns: int = Field(default=8, ge=1)
    agent_summarize_after_turns: int = Field(default=10, ge=1)
    agent_prompt_token_budget: int = Field(default=6000, ge=500)
    pending_action_ttl_s: int = Field(default=900, ge=60)
    conversation_idle_s: int = Field(default=1800, ge=60)
    default_emergency_number: str = "112"  # used when the hospital has none on file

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

    # --- Phase 5: notifications + scheduler (docs/decisions/phase-5-notifications.md) ---
    # Scheduler worker: poll interval, jobs per poll, retries (exponential backoff from
    # base, capped) before a job is FAILED.
    scheduler_poll_interval_s: float = Field(default=30.0, gt=0)
    scheduler_batch_size: int = Field(default=100, ge=1)
    scheduler_max_attempts: int = Field(default=5, ge=1)
    scheduler_backoff_base_s: int = Field(default=30, ge=1)
    scheduler_backoff_max_s: int = Field(default=3600, ge=1)
    # Outbox dispatcher poll interval when the outbox is empty.
    dispatcher_poll_interval_s: float = Field(default=1.0, gt=0)
    # Reminder lead times when the patient has no `reminder_lead_hours` preference (PRD 7.3).
    reminder_lead_hours_default: list[int] = Field(default_factory=lambda: [24, 2])
    # Follow-ups (FR-17, PRD 6.4): look-ahead window and the daily scan's hour (UTC).
    follow_up_window_days: int = Field(default=7, ge=1)
    follow_up_scan_hour_utc: int = Field(default=4, ge=0, le=23)  # ~09:30 IST


@lru_cache
def get_settings() -> Settings:
    return Settings()
