from __future__ import annotations

import pytest

from app.config import Settings, get_settings
from app.memory.models import EMBEDDING_DIM


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Integration fixtures export ENV/DATABASE_URL/REDIS_URL; unit tests must not see them."""
    for var in ("ENV", "DATABASE_URL", "REDIS_URL", "JWT_SECRET", "ENCRYPTION_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ENV", "dev")  # most tests are about other settings; see below
    return monkeypatch


def test_missing_env_fails_closed_as_prod(clean_env: pytest.MonkeyPatch) -> None:
    """Security review: a deploy that forgets ENV must not run as dev (no /dev/chat, secret
    checks on)."""
    clean_env.delenv("ENV")
    with pytest.raises(ValueError, match="ENV=prod"):
        Settings(_env_file=None)
    clean_env.setenv("JWT_SECRET", "a-real-secret")
    clean_env.setenv("ENCRYPTION_KEY", "a-real-key")
    s = Settings(_env_file=None)
    assert s.env == "prod" and s.is_deployed and not s.is_dev


def test_dev_defaults_are_local(clean_env: pytest.MonkeyPatch) -> None:
    s = Settings(_env_file=None)
    assert s.env == "dev"
    assert s.is_dev
    assert not s.is_deployed
    assert s.database_url.get_secret_value().startswith("postgresql+asyncpg://")
    assert s.redis_url.get_secret_value().startswith("redis://")
    assert s.slot_hold_ttl_s == 120
    assert s.offer_hold_ttl_s == 600
    assert s.max_agent_steps == 6


def test_env_overrides(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ENV", "prod")
    clean_env.setenv("JWT_SECRET", "a-real-secret")
    clean_env.setenv("ENCRYPTION_KEY", "a-real-key")
    clean_env.setenv("LLM_MODEL", "some/model")
    clean_env.setenv("OPENROUTER_API_KEY", "sk-test")
    s = Settings(_env_file=None)
    assert s.env == "prod"
    assert not s.is_dev
    assert s.llm_model == "some/model"
    assert s.openrouter_api_key.get_secret_value() == "sk-test"
    assert "sk-test" not in repr(s)


def test_invalid_env_rejected(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ENV", "banana")
    with pytest.raises(ValueError, match="env"):
        Settings(_env_file=None)


def test_test_env_is_accepted_and_is_neither_dev_nor_deployed(
    clean_env: pytest.MonkeyPatch,
) -> None:
    clean_env.setenv("ENV", "test")
    s = Settings(_env_file=None)
    assert not s.is_dev
    assert not s.is_deployed


def test_dsn_passwords_never_appear_in_repr_or_dump(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_URL", "postgresql+asyncpg://u:pg-s3cret@db/x")
    clean_env.setenv("REDIS_URL", "redis://:redis-s3cret@cache:6379/0")
    s = Settings(_env_file=None)
    exposed = repr(s) + str(s.model_dump())
    assert "pg-s3cret" not in exposed
    assert "redis-s3cret" not in exposed
    assert s.database_url.get_secret_value().endswith("@db/x")


@pytest.mark.parametrize("secret_var", ["WA_APP_SECRET", "WA_ACCESS_TOKEN", "JWT_SECRET"])
def test_other_secrets_are_masked_in_repr(clean_env: pytest.MonkeyPatch, secret_var: str) -> None:
    clean_env.setenv(secret_var, "very-secret-value")
    s = Settings(_env_file=None)
    assert "very-secret-value" not in repr(s)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_deployed_env_refuses_placeholder_jwt_secret(
    clean_env: pytest.MonkeyPatch, env: str
) -> None:
    clean_env.setenv("ENV", env)
    clean_env.setenv("ENCRYPTION_KEY", "a-real-key")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(_env_file=None)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_deployed_env_refuses_empty_encryption_key(clean_env: pytest.MonkeyPatch, env: str) -> None:
    clean_env.setenv("ENV", env)
    clean_env.setenv("JWT_SECRET", "a-real-secret")
    with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
        Settings(_env_file=None)


def test_deployed_env_refuses_empty_jwt_secret(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ENV", "prod")
    clean_env.setenv("JWT_SECRET", "")
    clean_env.setenv("ENCRYPTION_KEY", "a-real-key")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(_env_file=None)


def test_deployed_env_reports_every_missing_secret_at_once(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ENV", "prod")
    with pytest.raises(ValueError) as exc_info:
        Settings(_env_file=None)
    message = str(exc_info.value)
    assert "JWT_SECRET" in message and "ENCRYPTION_KEY" in message


def test_deployed_env_starts_with_real_secrets(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ENV", "prod")
    clean_env.setenv("JWT_SECRET", "a-real-secret")
    clean_env.setenv("ENCRYPTION_KEY", "a-real-key")
    s = Settings(_env_file=None)
    assert s.is_deployed


@pytest.mark.parametrize("env", ["dev", "test"])
def test_non_deployed_env_tolerates_placeholder_secrets(
    clean_env: pytest.MonkeyPatch, env: str
) -> None:
    clean_env.setenv("ENV", env)
    s = Settings(_env_file=None)
    assert s.jwt_secret.get_secret_value() == "change-me"
    assert s.encryption_key.get_secret_value() == ""


@pytest.mark.parametrize("var", ["SLOT_HOLD_TTL_S", "OFFER_HOLD_TTL_S", "MAX_AGENT_STEPS"])
@pytest.mark.parametrize("bad", ["0", "-1"])
def test_tunables_reject_non_positive_values(
    clean_env: pytest.MonkeyPatch, var: str, bad: str
) -> None:
    clean_env.setenv(var, bad)
    with pytest.raises(ValueError, match=var.lower()):
        Settings(_env_file=None)


def test_tunables_accept_overrides(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("SLOT_HOLD_TTL_S", "30")
    clean_env.setenv("OFFER_HOLD_TTL_S", "900")
    clean_env.setenv("MAX_AGENT_STEPS", "3")
    s = Settings(_env_file=None)
    assert (s.slot_hold_ttl_s, s.offer_hold_ttl_s, s.max_agent_steps) == (30, 900, 3)


def test_embedding_dim_default_matches_vector_columns(clean_env: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None).embedding_dim == EMBEDDING_DIM == 1536


def test_unknown_env_vars_are_ignored(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("SOME_UNRELATED_SETTING", "x")
    Settings(_env_file=None)  # must not raise (extra="ignore")


def test_get_settings_is_cached_until_cleared(clean_env: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    try:
        clean_env.setenv("LLM_MODEL", "first/model")
        first = get_settings()
        clean_env.setenv("LLM_MODEL", "second/model")
        assert get_settings() is first
        assert get_settings().llm_model == "first/model"
        get_settings.cache_clear()
        assert get_settings().llm_model == "second/model"
    finally:
        get_settings.cache_clear()
