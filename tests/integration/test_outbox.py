"""Outbox + dispatcher + idempotent consumers (PRD 7.6). Phase 2 exit criterion."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import new_id
from app.events.bus import InProcessEventBus
from app.events.envelope import (
    APPOINTMENT_BOOKED,
    APPOINTMENT_EVENTS,
    SLOT_FREED,
    EventEnvelope,
)
from app.events.models import OutboxEvent, ProcessedEvent
from app.events.outbox import add_event
from app.events.relay import OutboxDispatcher
from tests.helpers import Services, World


class Recorder:
    def __init__(self) -> None:
        self.seen: list[tuple[uuid.UUID, str]] = []
        self.fail_times = 0

    async def __call__(self, env: EventEnvelope, session: AsyncSession) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("consumer down")
        self.seen.append((env.event_id, env.type))


async def book_and_cancel(services: Services, world: World) -> None:
    hold = await services.appointments.hold(world.sharma, world.at(0, 9), hospital_scope=None)
    appt = await services.appointments.book(
        action_id=new_id(),
        patient_id=world.asha,
        booked_by=world.asha,
        doctor_id=world.sharma,
        slot_start=world.at(0, 9),
        lock_token=hold.token,
        hospital_scope=None,
    )
    await services.appointments.cancel(
        action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
    )


async def test_booked_and_slot_freed_delivered_exactly_once_across_two_runs(
    services: Services, world: World
) -> None:
    await book_and_cancel(services, world)
    bus = InProcessEventBus(services.sessions)
    rec = Recorder()
    bus.subscribe(APPOINTMENT_EVENTS, "test", rec, types={APPOINTMENT_BOOKED, SLOT_FREED})
    d = OutboxDispatcher(services.sessions, bus)
    assert await d.run_once() == 3
    assert await d.run_once() == 0
    assert Counter(t for _, t in rec.seen) == {APPOINTMENT_BOOKED: 1, SLOT_FREED: 1}


async def test_two_concurrent_dispatchers_deliver_once(services: Services, world: World) -> None:
    await book_and_cancel(services, world)
    bus = InProcessEventBus(services.sessions)
    rec = Recorder()
    bus.subscribe(APPOINTMENT_EVENTS, "test", rec)
    d1, d2 = OutboxDispatcher(services.sessions, bus), OutboxDispatcher(services.sessions, bus)
    sent = await asyncio.gather(d1.run_once(), d2.run_once())
    assert sum(sent) == 3
    assert len(rec.seen) == 3 and len(set(rec.seen)) == 3


async def test_redelivery_after_marking_failure_is_skipped_by_consumer(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Simulate a crash after consumers ran but before sent_at was committed."""
    async with sessions() as s:
        env = add_event(s, topic=APPOINTMENT_EVENTS, key="k", type=SLOT_FREED, payload={})
        await s.commit()
    bus = InProcessEventBus(sessions)
    rec = Recorder()
    bus.subscribe(APPOINTMENT_EVENTS, "test", rec)
    await bus.publish(APPOINTMENT_EVENTS, "k", env)  # delivered, but row still unsent
    await OutboxDispatcher(sessions, bus).run_once()  # redelivers
    assert rec.seen == [(env.event_id, SLOT_FREED)]


async def test_failing_consumer_is_retried_without_duplicating_others(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as s:
        add_event(s, topic=APPOINTMENT_EVENTS, key="k", type=SLOT_FREED, payload={})
        await s.commit()
    bus = InProcessEventBus(sessions)
    good, flaky = Recorder(), Recorder()
    flaky.fail_times = 1
    bus.subscribe(APPOINTMENT_EVENTS, "good", good)
    bus.subscribe(APPOINTMENT_EVENTS, "flaky", flaky)
    d = OutboxDispatcher(sessions, bus)
    assert await d.run_once() == 0  # flaky failed: row stays unsent, attempt recorded
    async with sessions() as s:
        row = await s.scalar(select(OutboxEvent))
        assert row is not None and row.attempts == 1 and row.last_error == "ConsumerFailed"
    assert await d.run_once() == 1
    assert len(good.seen) == 1 and len(flaky.seen) == 1
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(ProcessedEvent)) == 2
        assert (
            await s.scalar(
                select(func.count()).select_from(OutboxEvent).where(OutboxEvent.sent_at.is_(None))
            )
            == 0
        )


async def test_consumer_writes_roll_back_with_its_marker(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as s:
        env = add_event(s, topic=APPOINTMENT_EVENTS, key="k", type=SLOT_FREED, payload={})
        await s.commit()
    bus = InProcessEventBus(sessions)

    async def half_then_fail(e: EventEnvelope, session: AsyncSession) -> None:
        session.add(OutboxEvent(id=new_id(), topic="side", key="x", payload={}))
        raise RuntimeError("boom")

    bus.subscribe(APPOINTMENT_EVENTS, "bad", half_then_fail)
    await OutboxDispatcher(sessions, bus).run_once()
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(ProcessedEvent)) == 0
        assert (
            await s.scalar(
                select(func.count()).select_from(OutboxEvent).where(OutboxEvent.topic == "side")
            )
            == 0
        )
    assert env.version == 1


async def test_rolled_back_transaction_emits_nothing(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as s:
        add_event(s, topic=APPOINTMENT_EVENTS, key="k", type=SLOT_FREED, payload={})
        await s.rollback()
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_poison_event_is_dead_lettered_and_stops_blocking_its_key(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as s:
        poison = add_event(s, topic=APPOINTMENT_EVENTS, key="doc-1", type="bad", payload={})
        await s.flush()
        later_same_key = add_event(
            s, topic=APPOINTMENT_EVENTS, key="doc-1", type=SLOT_FREED, payload={}
        )
        other_key = add_event(s, topic=APPOINTMENT_EVENTS, key="doc-2", type=SLOT_FREED, payload={})
        await s.commit()
    bus = InProcessEventBus(sessions)
    rec = Recorder()

    async def handler(env: EventEnvelope, session: AsyncSession) -> None:
        if env.type == "bad":
            raise RuntimeError("bug")
        await rec(env, session)

    bus.subscribe(APPOINTMENT_EVENTS, "c", handler)
    d = OutboxDispatcher(sessions, bus)
    assert await d.run_once() == 1  # doc-2 flows; doc-1's later event waits behind the poison
    assert rec.seen == [(other_key.event_id, SLOT_FREED)]
    for _ in range(4):
        await d.run_once()
    assert (later_same_key.event_id, SLOT_FREED) in rec.seen
    async with sessions() as s:
        dead = await s.get(OutboxEvent, poison.event_id)
    assert dead is not None and dead.dead_at is not None and dead.attempts == 5
    assert await d.run_once() == 0
