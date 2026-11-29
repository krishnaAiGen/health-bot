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
    # Reasoning ("thinking") off by default: booking is a simple tool-calling task, and with it
    # on, OpenRouter models expect reasoning_details to be passed back on every tool turn.
    llm_reasoning: bool = False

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

    # Phase 8: RAG / FAQ and helpdesk handoff (docs/decisions/phase-8-rag-handoff.md).
    # Chunk size and overlap are estimated tokens (~4 chars per token). `rag_min_score` is the
    # cosine similarity a chunk needs to be used; below it the FAQ answer is "I don't have
    # that information". A helpdesk reply pauses the bot on that thread for handoff_pause_s.
    rag_chunk_tokens: int = Field(default=800, ge=50)
    rag_chunk_overlap_tokens: int = Field(default=100, ge=0)
    rag_top_k: int = Field(default=5, ge=1, le=20)
    rag_min_score: float = Field(default=0.3, ge=0.0, le=1.0)
    rag_max_upload_bytes: int = Field(default=10_000_000, ge=1024)
    handoff_pause_s: int = Field(default=1800, ge=60)
    jwt_leeway_s: int = Field(default=30, ge=0)

    # Phase 9: hospital adapters (PRD 7.4). Every adapter call has a timeout and bounded retry
    # (transport errors only, same idempotency key), behind a circuit breaker per hospital.
    adapter_timeout_s: float = Field(default=8.0, gt=0)
    adapter_retries: int = Field(default=2, ge=0)
    adapter_backoff_s: float = Field(default=0.2, ge=0)
    # Breaker opens after N failed calls within the window; after the cool-down one probe call
    # is let through (half-open) and decides whether it closes again.
    adapter_breaker_failures: int = Field(default=5, ge=1)
    adapter_breaker_window_s: float = Field(default=60.0, gt=0)
    adapter_breaker_cooldown_s: float = Field(default=30.0, gt=0)
    # Sync worker: slots every 5 min for the next 14 days; doctor list once a day.
    slot_sync_interval_s: int = Field(default=300, ge=10)
    slot_sync_days: int = Field(default=14, ge=1, le=60)
    doctor_sync_interval_s: int = Field(default=86400, ge=60)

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
