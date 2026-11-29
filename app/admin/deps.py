"""FastAPI dependencies shared by the admin routers."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel.message_log import LoggingWhatsAppClient, MessageLogger
from app.db import get_session_factory
from app.redis import get_redis


def admin_sessions() -> async_sessionmaker[AsyncSession]:
    return get_session_factory()


def admin_redis() -> Redis:
    return get_redis()


def admin_whatsapp(request: Request) -> Any:
    """The outbound WhatsApp client for helpdesk replies, always logging to message_log.

    Uses `app.state.wa` when the process set one (phase 7 wires the Graph API client there),
    else the dev agent runtime's client (ENV=dev, fake WhatsApp)."""
    wa = getattr(request.app.state, "wa", None)
    if wa is None:
        agent = getattr(request.app.state, "agent", None)
        wa = agent.deps.wa if agent is not None else None
    if wa is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "WhatsApp is not configured")
    if not isinstance(wa, LoggingWhatsAppClient):
        wa = LoggingWhatsAppClient(wa, MessageLogger(get_session_factory()))
    return wa
