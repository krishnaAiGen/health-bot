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

    # --- Phase 7: WhatsApp channel (docs/decisions/phase-7-channel.md) -------------------
    # Provider REST clients: Meta Graph base URL (alternate provider), timeout, and retries
    # on 429/5xx/connect errors with exponential backoff (Retry-After wins when larger).
    wa_graph_base_url: str = "https://graph.facebook.com"
    wa_send_timeout_s: float = Field(default=10.0, gt=0)
    wa_send_max_attempts: int = Field(default=4, ge=1)
    wa_send_backoff_s: float = Field(default=0.5, ge=0)
    # Free-form sends (text/buttons/list) only within 24 h of the patient's last inbound.
    wa_session_window_s: int = Field(default=24 * 3600, ge=60)
    # Webhook: `wa:seen:{id}` dedupe TTL and `rl:{phone}` messages per minute (PRD 8.2).
    wa_dedupe_ttl_s: int = Field(default=24 * 3600, ge=60)
    wa_rate_limit_per_min: int = Field(default=20, ge=1)
    # Inbound queue: Redis Streams `{inbound_stream}:{n}` for n in range(partitions),
    # partitioned by crc32(phone); one consumer group; dead letters go to inbound_dlq_stream.
    inbound_stream: str = "inbound:messages"
    inbound_group: str = "agent-workers"
    inbound_dlq_stream: str = "inbound:dlq"
    inbound_partitions: int = Field(default=4, ge=1, le=64)
    inbound_stream_maxlen: int = Field(default=100_000, ge=1000)
    inbound_max_deliveries: int = Field(default=5, ge=1)
    # A delivery left unacked this long (crashed worker, failed turn) is reclaimed.
    inbound_claim_idle_ms: int = Field(default=60_000, ge=0)
    # Agent worker: entries read per partition per poll, and the blocking read timeout.
    worker_batch: int = Field(default=10, ge=1)
    worker_block_ms: int = Field(default=2000, ge=0)

    # --- Phase 7: WhatsApp provider (Twilio by user decision; "meta" = Cloud API) ---------
    # The webhook and the worker pick the provider from WA_PROVIDER. Twilio signs webhooks
    # with the auth token over the exact public URL it called, so that URL is configured
    # (the ngrok / load-balancer URL), never taken from the request behind a proxy.
    wa_provider: Literal["twilio", "meta"] = "twilio"
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_whatsapp_from: str = ""  # default sender "+14155238886" (channel id fallback)
    twilio_webhook_url: str = ""  # e.g. https://<id>.ngrok-free.app/webhooks/whatsapp
    twilio_api_base_url: str = "https://api.twilio.com"
    twilio_content_base_url: str = "https://content.twilio.com"
    # In-session quick-reply Content templates (created by `python -m app.channel.twilio_setup`)
    twilio_content_sid_buttons1: str = ""
    twilio_content_sid_buttons2: str = ""
    twilio_content_sid_buttons3: str = ""
    # Approved business-initiated templates: app/notifications/templates.py name -> ContentSid,
    # as JSON, e.g. {"appointment_reminder": "HX..."}.
    twilio_template_sids: dict[str, str] = Field(default_factory=dict)

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def is_deployed(self) -> bool:
        return self.env in ("staging", "prod")

    def channel_config_problems(self) -> list[str]:
        """What a deployed webhook/worker needs for the configured provider. Checked when
        those processes start (and the webhook fails closed per request) rather than in the
        model validator, so tooling that only needs DB settings still loads."""
        problems: list[str] = []
        if self.wa_provider == "twilio":
            if not self.twilio_auth_token.get_secret_value():
                problems.append("TWILIO_AUTH_TOKEN must be set")
            if not self.twilio_account_sid:
                problems.append("TWILIO_ACCOUNT_SID must be set")
            if not self.twilio_webhook_url:
                problems.append("TWILIO_WEBHOOK_URL must be set")
        else:
            if not self.wa_app_secret.get_secret_value():
                problems.append("WA_APP_SECRET must be set")
            if not self.wa_access_token.get_secret_value():
                problems.append("WA_ACCESS_TOKEN must be set")
        return problems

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
        # Phase 7: a deployment that configures the Twilio channel (WA_PROVIDER or any
        # TWILIO_* set) must have the auth token, or every webhook would be unverifiable.
        # Processes that never mention the channel (migrations, admin tools) still load; the
        # webhook and worker check `channel_config_problems()` themselves.
        channel_configured = any(
            f == "wa_provider" or f.startswith("twilio_") for f in self.model_fields_set
        )
        if (
            channel_configured
            and self.wa_provider == "twilio"
            and not self.twilio_auth_token.get_secret_value()
        ):
            problems.append("TWILIO_AUTH_TOKEN must be set when WA_PROVIDER=twilio")
        if problems:
            raise ValueError(f"insecure configuration for ENV={self.env}: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
