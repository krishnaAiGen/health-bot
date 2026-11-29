"""Local (dev / CLI) agent runtime: Postgres checkpointer, fake WhatsApp, real or demo model."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog

from app.agent.demo_model import DemoChatModel
from app.agent.llm import LLMNotConfigured, make_chat_model
from app.agent.runtime import AgentRuntime, build_deps, build_runtime, postgres_checkpointer
from app.channel.fake_client import FakeWhatsAppClient
from app.config import Settings
from app.db import get_session_factory
from app.redis import get_redis

log = structlog.get_logger(__name__)


def pick_models(settings: Settings, mode: str = "auto") -> tuple[Any, Any, str]:
    if mode == "demo":
        return DemoChatModel(), DemoChatModel(), "demo"
    try:
        return make_chat_model(settings), make_chat_model(settings, small=True), "openrouter"
    except LLMNotConfigured:
        if mode == "real":
            raise
        return DemoChatModel(), DemoChatModel(), "demo"


def pick_embeddings(settings: Settings, model_kind: str) -> Any:
    from app.memory.embeddings import make_embeddings

    return make_embeddings(settings, offline=model_kind == "demo")


@asynccontextmanager
async def local_runtime(
    settings: Settings, *, mode: str = "auto"
) -> AsyncIterator[tuple[AgentRuntime, FakeWhatsAppClient, str]]:
    llm, small, kind = pick_models(settings, mode)
    wa = FakeWhatsAppClient()
    async with postgres_checkpointer(settings) as saver:
        deps = build_deps(
            settings,
            get_session_factory(),
            get_redis(),
            wa=wa,
            llm=llm,
            small_llm=small,
            embeddings=pick_embeddings(settings, kind),
        )
        yield build_runtime(deps, saver), wa, kind
