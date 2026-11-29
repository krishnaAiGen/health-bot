"""Module-level engine / Redis singletons (app/db.py, app/redis.py). Nothing connects here."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import db as app_db
from app import redis as app_redis
from app.config import get_settings


@pytest.fixture
def isolated_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(app_db, "_engine", None)
    monkeypatch.setattr(app_db, "_session_factory", None)
    monkeypatch.setattr(app_redis, "_client", None)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_get_engine_returns_the_same_engine_until_disposed(isolated_runtime: None) -> None:
    first = app_db.get_engine()
    assert app_db.get_engine() is first
    await app_db.dispose_engine()
    assert app_db.get_engine() is not first
    await app_db.dispose_engine()


async def test_dispose_engine_also_resets_the_session_factory(isolated_runtime: None) -> None:
    factory = app_db.get_session_factory()
    assert app_db.get_session_factory() is factory
    await app_db.dispose_engine()
    assert app_db.get_session_factory() is not factory
    await app_db.dispose_engine()


async def test_dispose_engine_is_safe_when_nothing_was_created(isolated_runtime: None) -> None:
    await app_db.dispose_engine()
    assert app_db._engine is None and app_db._session_factory is None


def test_engine_uses_pre_ping_and_the_configured_url(isolated_runtime: None) -> None:
    engine = app_db.get_engine()
    assert engine.pool._pre_ping is True
    assert engine.url.host == "127.0.0.1" and engine.url.port == 1


def test_engine_url_repr_hides_the_password(isolated_runtime: None) -> None:
    assert ":p@" not in str(app_db.get_engine().url)


async def test_get_session_yields_a_session_bound_to_the_shared_engine(
    isolated_runtime: None,
) -> None:
    sessions = [s async for s in app_db.get_session()]
    assert len(sessions) == 1
    assert isinstance(sessions[0], AsyncSession)
    assert sessions[0].bind is app_db.get_engine()
    await app_db.dispose_engine()


async def test_get_redis_returns_the_same_client_until_closed(isolated_runtime: None) -> None:
    first = app_redis.get_redis()
    assert app_redis.get_redis() is first
    await app_redis.close_redis()
    assert app_redis.get_redis() is not first
    await app_redis.close_redis()


async def test_close_redis_is_safe_when_nothing_was_created(isolated_runtime: None) -> None:
    await app_redis.close_redis()
    assert app_redis._client is None


def test_redis_client_decodes_responses_and_has_connect_timeout(isolated_runtime: None) -> None:
    kwargs = app_redis.get_redis().connection_pool.connection_kwargs
    assert kwargs["decode_responses"] is True
    assert kwargs["socket_connect_timeout"] == 2
    assert kwargs["socket_timeout"] == 2
    assert kwargs["port"] == 1
