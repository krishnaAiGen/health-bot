"""FastAPI application factory with ops endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from app.config import get_settings
from app.db import EMBEDDING_DIM, dispose_engine, get_session_factory
from app.logging import configure_logging
from app.redis import close_redis, get_redis

log = structlog.get_logger(__name__)
READY_CHECK_TIMEOUT_S = 2.0


async def _ping_postgres() -> None:
    async with get_session_factory()() as session:
        await session.execute(text("SELECT 1"))


async def _ping_redis() -> None:
    await get_redis().ping()


async def _check(probe: Callable[[], Awaitable[None]]) -> str:
    """Run a readiness probe with a timeout; never expose internals to the caller."""
    try:
        await asyncio.wait_for(probe(), timeout=READY_CHECK_TIMEOUT_S)
    except Exception as exc:
        log.warning("readiness_check_failed", probe=probe.__name__, error=type(exc).__name__)
        return "error"
    return "ok"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = get_settings()
    if settings.embedding_dim != EMBEDDING_DIM:
        msg = (
            f"EMBEDDING_DIM={settings.embedding_dim} does not match the vector({EMBEDDING_DIM}) "
            "columns; changing the dimension requires a migration"
        )
        raise RuntimeError(msg)
    if settings.is_dev:
        # PRD 9.5: /dev/chat runs the real graph with the fake WhatsApp client, ENV=dev only.
        from app.agent.local import local_runtime

        async with local_runtime(settings) as (runtime, wa, kind):
            app.state.agent, app.state.fake_wa = runtime, wa
            log.info("dev_chat_enabled", model=kind)
            yield
    else:
        yield
    await dispose_engine()
    await close_redis()


def create_app() -> FastAPI:
    app = FastAPI(title="Hospital WhatsApp Agent", version="0.1.0", lifespan=lifespan)
    from app.extensions import routers

    for router in routers():
        app.include_router(router)
    if get_settings().is_dev:
        from app.dev.router import router as dev_router

        app.include_router(dev_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(response: Response) -> dict[str, str]:
        checks = {
            "postgres": await _check(_ping_postgres),
            "redis": await _check(_ping_redis),
        }
        if any(v != "ok" for v in checks.values()):
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return checks

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()
