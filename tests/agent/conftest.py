"""Agent harness: real services on testcontainers, scripted LLM, fake WhatsApp, memory saver."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from langchain_core.messages import BaseMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.llm import FakeChatModel
from app.agent.runner import new_message_id
from app.agent.runtime import AgentRuntime, build_deps, build_runtime
from app.channel.fake_client import FakeWhatsAppClient, SentMessage
from app.channel.normalize import InboundMessage
from app.config import Settings
from tests.helpers import CHANNEL_ID, PHONE_A, World


@dataclass
class Chat:
    runtime: AgentRuntime
    llm: FakeChatModel
    small: FakeChatModel
    wa: FakeWhatsAppClient
    world: World
    phone: str = PHONE_A
    channel: str = CHANNEL_ID

    async def send(
        self, *, text: str | None = None, payload: str | None = None, phone: str | None = None
    ) -> list[SentMessage]:
        self.wa.drain()
        msg = InboundMessage(
            message_id=new_message_id(),
            channel_id=self.channel,
            phone=phone or self.phone,
            type="button" if payload else "text",
            text=text,
            payload=payload,
        )
        await self.runtime.runner.handle(msg)
        return self.wa.drain()

    async def say(self, text: str, **kw: Any) -> list[SentMessage]:
        return await self.send(text=text, **kw)

    async def tap(self, payload: str, **kw: Any) -> list[SentMessage]:
        return await self.send(payload=payload, **kw)

    async def state(self, phone: str | None = None) -> dict[str, Any]:
        cfg = self.runtime.runner.config(f"{self.channel}:{phone or self.phone}")
        snap = await self.runtime.graph.aget_state(cfg)
        return dict(snap.values)

    async def paused(self) -> bool:
        return await self.runtime.runner.is_paused(f"{self.channel}:{self.phone}")


def make_settings(**overrides: Any) -> Settings:
    return Settings(env="test", **overrides)


@pytest.fixture
async def chat(
    sessions: async_sessionmaker[AsyncSession], redis_client: Redis, world: World
) -> AsyncIterator[Chat]:
    llm, small, wa = FakeChatModel(), FakeChatModel(), FakeWhatsAppClient()
    deps = build_deps(make_settings(), sessions, redis_client, wa=wa, llm=llm, small_llm=small)
    runtime = build_runtime(deps, InMemorySaver())
    yield Chat(runtime, llm, small, wa, world)


def tool_results(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    return [json.loads(str(m.content)) for m in messages if isinstance(m, ToolMessage)]


def last_tool(messages: list[BaseMessage]) -> dict[str, Any]:
    results = tool_results(messages)
    assert results, "no tool result in prompt"
    return results[-1]


def uid(value: str) -> uuid.UUID:
    return uuid.UUID(value)
