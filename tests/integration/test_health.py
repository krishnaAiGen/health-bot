from __future__ import annotations

import httpx
import pytest

from app.config import get_settings
from app.main import create_app


async def test_health_and_ready(app_runtime: None) -> None:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/healthz")
        assert health.status_code == 200 and health.json() == {"status": "ok"}

        ready = await client.get("/readyz")
        assert ready.status_code == 200, ready.text
        assert ready.json() == {"postgres": "ok", "redis": "ok"}

        metrics = await client.get("/metrics")
        assert metrics.status_code == 200
        assert b"python_info" in metrics.content


async def test_readyz_returns_503_and_names_redis_when_redis_is_unreachable(
    app_runtime: None, monkeypatch: pytest.MonkeyPatch, closed_port: int
) -> None:
    monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{closed_port}/0")
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/readyz")
    assert ready.status_code == 503, ready.text
    assert ready.json() == {"postgres": "ok", "redis": "error"}


async def test_readyz_returns_503_and_names_postgres_when_postgres_is_unreachable(
    app_runtime: None, monkeypatch: pytest.MonkeyPatch, closed_port: int
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"postgresql+asyncpg://u:p@127.0.0.1:{closed_port}/x")
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/readyz")
    assert ready.status_code == 503, ready.text
    assert ready.json() == {"postgres": "error", "redis": "ok"}


async def test_readyz_does_not_leak_exception_details_or_dsn(
    app_runtime: None, monkeypatch: pytest.MonkeyPatch, closed_port: int
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql+asyncpg://u:topsecret@127.0.0.1:{closed_port}/x"
    )
    monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{closed_port}/0")
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/readyz")
    assert ready.status_code == 503
    assert set(ready.json().values()) == {"error"}
    assert "topsecret" not in ready.text and "Error" not in ready.text


async def test_healthz_stays_200_when_dependencies_are_down(
    app_runtime: None, monkeypatch: pytest.MonkeyPatch, closed_port: int
) -> None:
    """Liveness must not depend on Postgres/Redis, or a dependency outage restarts every pod."""
    monkeypatch.setenv("DATABASE_URL", f"postgresql+asyncpg://u:p@127.0.0.1:{closed_port}/x")
    monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{closed_port}/0")
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/healthz")
    assert health.status_code == 200 and health.json() == {"status": "ok"}


async def test_readiness_probe_times_out_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app import main as app_main

    async def _hangs() -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(app_main, "READY_CHECK_TIMEOUT_S", 0.01)
    assert await app_main._check(_hangs) == "error"


async def test_readiness_probe_reports_ok_when_probe_succeeds() -> None:
    from app import main as app_main

    async def _fine() -> None:
        return None

    assert await app_main._check(_fine) == "ok"


async def test_lifespan_shutdown_disposes_engine_and_closes_redis(app_runtime: None) -> None:
    from app import db as app_db
    from app import redis as app_redis
    from app.main import lifespan

    app = create_app()
    async with lifespan(app):
        app_db.get_engine()
        app_redis.get_redis()
        assert app_db._engine is not None and app_redis._client is not None
    assert app_db._engine is None
    assert app_redis._client is None
