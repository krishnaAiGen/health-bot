"""Runs one inbound message through the graph: new turn, or resume of a paused confirmation."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from redis.asyncio import Redis

from app.admin.pause import is_bot_paused
from app.agent.deps import AgentDeps
from app.agent.nodes.agent import LLM_ERROR_REPLY, STEP_CAP_REPLY
from app.agent.safety import is_emergency
from app.channel.normalize import InboundMessage

log = structlog.get_logger(__name__)

THREAD_LOCK_TTL_S = 30
THREAD_LOCK_WAIT_S = 20.0
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end
return 0
"""
_EXTEND = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) end
return 0
"""


class ThreadBusy(Exception):
    pass


@asynccontextmanager
async def thread_lock(
    redis: Redis,
    thread_id: str,
    *,
    ttl_s: int = THREAD_LOCK_TTL_S,
    wait_s: float = THREAD_LOCK_WAIT_S,
) -> AsyncIterator[None]:
    """`thread:lock:{thread_id}`: one graph run per thread at a time (PRD 8.2).

    A heartbeat extends the TTL while the owner is still running, so a long turn (several
    LLM calls plus a hospital booking) never lets a second message in mid-run; if the
    process dies, the lock lapses after `ttl_s`."""
    key, token = f"thread:lock:{thread_id}", secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while not await redis.set(key, token, nx=True, ex=ttl_s):
        if loop.time() > deadline:
            raise ThreadBusy(thread_id)
        await asyncio.sleep(0.05)

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(ttl_s / 3)
            await redis.eval(_EXTEND, 1, key, token, ttl_s)

    beat = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat
        await redis.eval(_RELEASE, 1, key, token)


def recursion_limit(max_agent_steps: int) -> int:
    """Each ReAct step can take ~3 supersteps (agent, tools, confirm); leave headroom so the
    step cap, not the recursion limit, is what normally stops a runaway turn."""
    return 4 * max_agent_steps + 15


class AgentRunner:
    def __init__(self, graph: Any, deps: AgentDeps) -> None:
        self.graph = graph
        self.deps = deps

    def config(self, thread_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": recursion_limit(self.deps.settings.max_agent_steps),
        }

    async def is_paused(self, thread_id: str) -> bool:
        snap = await self.graph.aget_state(self.config(thread_id))
        return bool(getattr(snap, "interrupts", ()))

    async def handle(self, msg: InboundMessage) -> None:
        thread_id = msg.thread_id
        async with thread_lock(self.deps.redis, thread_id):
            await self.deps.message_log.log(
                channel_id=msg.channel_id,
                phone=msg.phone,
                direction="inbound",
                type=msg.type,
                body={"text": msg.text, "payload": msg.payload},
                wa_message_id=msg.message_id,
            )
            if await is_bot_paused(self.deps.redis, thread_id):
                # A human is replying: the LLM stays quiet, but the patient's message still
                # refreshes the 24 h window, and deterministic taps (waitlist offer, Confirm,
                # consent) and emergencies still go through the graph.
                patient = await self.deps.patients.get_by_phone(msg.phone)
                if patient is not None:
                    await self.deps.patients.touch_inbound(patient.id)
                if not msg.payload and not is_emergency(msg.text):
                    log.info("bot_paused_skip_turn", thread_id=thread_id)
                    return
            config = self.config(thread_id)
            payload = msg.model_dump(mode="json")
            try:
                if await self.is_paused(thread_id):
                    await self.graph.ainvoke(Command(resume=payload), config)
                else:
                    # A run that died mid-graph left `next` set without an interrupt; a new
                    # input starts from START and `ingest` repairs the dangling tool calls.
                    await self.graph.ainvoke({"inbound": payload}, config)
            except GraphRecursionError:
                log.warning("graph_recursion_limit", thread_id=thread_id)
                await self._give_up(msg, "graph recursion limit reached", STEP_CAP_REPLY)
            except AssertionError:
                raise  # test fakes signal script errors this way; never swallow them
            except Exception:
                log.exception("graph_run_failed", thread_id=thread_id)
                await self.deps.wa.send_text(msg.channel_id, msg.phone, LLM_ERROR_REPLY)
            await self._after_turn(config)

    async def _after_turn(self, config: dict[str, Any]) -> None:
        """Debounce conversation.ended after every turn, whichever way it ended."""
        if self.deps.memory is None:
            return
        try:
            values = (await self.graph.aget_state(config)).values
            if values.get("patient_id"):
                await self.deps.memory.schedule_conversation_end(
                    patient_id=uuid.UUID(values["patient_id"]),
                    thread_id=values["thread_id"],
                    channel_id=values["channel_id"],
                    phone=values["phone"],
                    started_at=values.get("conversation_started_at"),
                    about_others=bool(values.get("conversation_about_others")),
                )
        except Exception:
            log.exception("conversation_end_schedule_failed")

    async def _give_up(self, msg: InboundMessage, reason: str, reply: str) -> None:
        patient = await self.deps.patients.get_by_phone(msg.phone)
        hospital = await self.deps.directory.hospital_for_channel(msg.channel_id)
        await self.deps.handoffs.open_ticket(
            hospital_id=hospital.id if hospital else None,
            patient_id=patient.id if patient else None,
            thread_id=msg.thread_id,
            reason=reason,
        )
        await self.deps.wa.send_text(msg.channel_id, msg.phone, reply)


def new_message_id() -> str:
    return f"dev.{uuid.uuid4().hex}"
