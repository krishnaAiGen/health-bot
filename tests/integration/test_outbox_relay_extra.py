"""OutboxDispatcher: standby while another dispatcher is active, dead-letter under
concurrency, and the run_forever loop (fake sleep, no real waiting)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events import relay
from app.events.envelope import APPOINTMENT_EVENTS, SLOT_FREED, EventEnvelope
from app.events.models import OutboxEvent
from app.events.outbox import add_event
from app.events.relay import MAX_ATTEMPTS, OutboxDispatcher


class GatedBus:
    """Publishes into `seen`; the first publish waits on `release` so a test can run a second
    dispatcher while the first one holds the advisory lock. `fail_types` always raise."""

    def __init__(self, fail_types: set[str] | None = None) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.gate_first = True
        self.fail_types = fail_types or set()
        self.seen: list[tuple[str, uuid.UUID]] = []

    async def publish(self, topic: str, key: str, envelope: EventEnvelope) -> None:
        if self.gate_first:
            self.gate_first = False
            self.entered.set()
            await self.release.wait()
        if envelope.type in self.fail_types:
            raise RuntimeError("poison")
        self.seen.append((envelope.type, envelope.event_id))


async def stage(
    sessions: async_sessionmaker[AsyncSession], *events: tuple[str, str]
) -> list[EventEnvelope]:
    """(key, type) pairs, committed in order."""
    out = []
    async with sessions() as s:
        for key, type_ in events:
            out.append(add_event(s, topic=APPOINTMENT_EVENTS, key=key, type=type_, payload={}))
            await s.flush()
        await s.commit()
    return out


async def outbox(sessions: async_sessionmaker[AsyncSession], event_id: uuid.UUID) -> OutboxEvent:
    async with sessions() as s:
        row = await s.get(OutboxEvent, event_id)
    assert row is not None
    return row


async def test_second_dispatcher_is_a_standby_while_first_holds_the_lock(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await stage(sessions, ("k1", SLOT_FREED), ("k2", SLOT_FREED))
    bus = GatedBus()
    active = asyncio.create_task(OutboxDispatcher(sessions, bus).run_once())
    await bus.entered.wait()
    assert await OutboxDispatcher(sessions, bus).run_once() == 0  # standby, sends nothing
    bus.release.set()
    assert await active == 2
    assert len(bus.seen) == 2


async def test_poison_event_dead_letters_once_even_with_a_concurrent_dispatcher(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """At its last attempt the poison row is dead-lettered exactly once (attempts == MAX, not
    more), and the later event with the same key is delivered once in the same run."""
    poison, later = await stage(sessions, ("doc-1", "bad"), ("doc-1", SLOT_FREED))
    async with sessions() as s:
        row = await s.get(OutboxEvent, poison.event_id)
        assert row is not None
        row.attempts = MAX_ATTEMPTS - 1
        await s.commit()
    bus = GatedBus(fail_types={"bad"})
    active = asyncio.create_task(OutboxDispatcher(sessions, bus).run_once())
    await bus.entered.wait()
    standby = await OutboxDispatcher(sessions, bus).run_once()
    bus.release.set()
    assert (standby, await active) == (0, 1)
    dead = await outbox(sessions, poison.event_id)
    assert dead.attempts == MAX_ATTEMPTS and dead.dead_at is not None
    assert dead.last_error == "RuntimeError" and dead.sent_at is None
    assert bus.seen == [(SLOT_FREED, later.event_id)]
    assert await OutboxDispatcher(sessions, bus).run_once() == 0  # nothing left to send


async def test_failed_attempts_below_max_keep_blocking_only_their_key(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    poison, blocked, free = await stage(
        sessions, ("doc-1", "bad"), ("doc-1", SLOT_FREED), ("doc-2", SLOT_FREED)
    )
    bus = GatedBus(fail_types={"bad"})
    bus.gate_first = False
    d = OutboxDispatcher(sessions, bus)
    for attempt in range(1, MAX_ATTEMPTS):
        await d.run_once()
        row = await outbox(sessions, poison.event_id)
        assert row.attempts == attempt and row.dead_at is None
        assert (await outbox(sessions, blocked.event_id)).sent_at is None
    assert bus.seen == [(SLOT_FREED, free.event_id)]


async def test_dead_lettered_rows_are_never_retried(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    (poison,) = await stage(sessions, ("doc-1", "bad"))
    bus = GatedBus(fail_types={"bad"})
    bus.gate_first = False
    d = OutboxDispatcher(sessions, bus)
    for _ in range(MAX_ATTEMPTS + 3):
        await d.run_once()
    assert (await outbox(sessions, poison.event_id)).attempts == MAX_ATTEMPTS


async def test_batch_size_limits_one_run(sessions: async_sessionmaker[AsyncSession]) -> None:
    await stage(sessions, *[(f"k{i}", SLOT_FREED) for i in range(5)])
    bus = GatedBus()
    bus.gate_first = False
    d = OutboxDispatcher(sessions, bus, batch_size=2)
    assert [await d.run_once() for _ in range(4)] == [2, 2, 1, 0]
    async with sessions() as s:
        unsent = list(await s.scalars(select(OutboxEvent).where(OutboxEvent.sent_at.is_(None))))
    assert unsent == []


# --------------------------------------------------------------------------- run_forever


class StopLoop(Exception):
    pass


async def test_run_forever_survives_a_failing_batch_and_sleeps_only_when_idle(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    d = OutboxDispatcher(sessions, GatedBus())
    results: list[Any] = [3, RuntimeError("db blip"), 0]
    sleeps: list[float] = []

    async def fake_run_once() -> int:
        item = results.pop(0)
        if isinstance(item, Exception):
            raise item
        return int(item)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if not results:
            raise StopLoop

    monkeypatch.setattr(d, "run_once", fake_run_once)
    monkeypatch.setattr(relay, "asyncio", SimpleNamespace(sleep=fake_sleep))
    with pytest.raises(StopLoop):
        await d.run_forever(interval_s=0.25)
    # busy batch: no sleep; failed batch counts as idle; empty batch: sleep
    assert sleeps == [0.25, 0.25]
