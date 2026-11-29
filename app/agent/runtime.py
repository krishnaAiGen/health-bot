"""Builds AgentDeps + graph + runner for the API (dev chat), the CLI and tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Checkpointer
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.service import HandoffService
from app.agent.deps import AgentDeps
from app.agent.graph import build_graph
from app.agent.runner import AgentRunner
from app.appointments.pending import PendingActions
from app.appointments.service import AppointmentService
from app.channel.message_log import LoggingWhatsAppClient, MessageLogger
from app.config import Settings
from app.hospitals.service import Directory
from app.integrations.registry import AdapterRegistry
from app.patients.service import PatientService
from app.tools.registry import ToolRegistry, build_registry


@dataclass
class AgentRuntime:
    deps: AgentDeps
    registry: ToolRegistry
    graph: Any
    runner: AgentRunner


def build_deps(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    *,
    wa: Any,
    llm: Any,
    small_llm: Any,
    adapters: AdapterRegistry | None = None,
    embeddings: Any = None,
) -> AgentDeps:
    directory = Directory(sessions)
    patients = PatientService(sessions)
    message_log = MessageLogger(sessions)
    deps = AgentDeps(
        settings=settings,
        sessions=sessions,
        redis=redis,
        wa=LoggingWhatsAppClient(wa, message_log),
        patients=patients,
        directory=directory,
        appointments=AppointmentService(
            sessions,
            redis,
            adapters or AdapterRegistry(sessions),
            directory=directory,
            patients=patients,
            hold_ttl_s=settings.slot_hold_ttl_s,
        ),
        pending=PendingActions(sessions),
        handoffs=HandoffService(sessions),
        message_log=message_log,
        llm=llm,
        small_llm=small_llm,
    )
    attach_memory(deps, embeddings)
    return deps


def attach_memory(deps: AgentDeps, embeddings: Any) -> None:
    """The memory tools are always registered, so the Memory service is always wired; without
    a configured embedding model it uses the offline hashing embedder."""
    from app.memory.embeddings import HashEmbeddings
    from app.memory.service import MemoryService

    deps.memory = MemoryService(
        deps.sessions,
        embeddings if embeddings is not None else HashEmbeddings(),
        patients=deps.patients,
        directory=deps.directory,
    )


def build_runtime(deps: AgentDeps, checkpointer: Checkpointer) -> AgentRuntime:
    registry = build_registry(extra_tools())
    graph = build_graph(deps, registry, checkpointer)
    return AgentRuntime(deps, registry, graph, AgentRunner(graph, deps))


def extra_tools() -> tuple[Any, ...]:
    from app.tools.memory_tools import MEMORY_TOOLS

    return tuple(MEMORY_TOOLS)


def psycopg_url(sqlalchemy_url: str) -> str:
    """The checkpointer uses psycopg; SQLAlchemy uses asyncpg. Same database."""
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


# LangGraph owns its checkpoint tables; they live in their own schema so Alembic (which owns
# `public`) never sees them as drift and a downgrade never touches them.
CHECKPOINT_SCHEMA = "langgraph"


@asynccontextmanager
async def postgres_checkpointer(settings: Settings) -> AsyncIterator[AsyncPostgresSaver]:
    import psycopg

    url = psycopg_url(settings.database_url.get_secret_value())
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {CHECKPOINT_SCHEMA}")
    sep = "&" if "?" in url else "?"
    scoped = f"{url}{sep}options=-csearch_path%3D{CHECKPOINT_SCHEMA}"
    async with AsyncPostgresSaver.from_conn_string(scoped) as saver:
        await saver.setup()  # creates LangGraph checkpoint tables if missing
        yield saver
