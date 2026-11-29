"""Waitlist-events hook, concurrent reminder delivery, and the `python -m app.workers` wiring."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import workers
from app.config import Settings
from app.events.envelope import (
    APPOINTMENT_EVENTS,
    CONVERSATION_EVENTS,
    WAITLIST_EVENTS,
    EventEnvelope,
)
from app.events.relay import OutboxDispatcher
from app.notifications import templates
from app.notifications.consumer import OFFER_CREATED, OFFER_EXPIRED
from app.notifications.service import FOLLOW_UP_SCAN_JOB, REMINDER_JOB
from app.scheduler.models import JobStatus
from app.scheduler.worker import SchedulerWorker
from tests.helpers import Services, World
from tests.phase5_helpers import (
    Clock,
    book,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    jobs_of,
)


async def test_offer_expired_sends_template_and_offer_created_is_a_no_op(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    payload = {
        "offer_id": "o1",
        "patient_id": str(world.asha),
        "hospital_id": str(world.hospital_id),
    }
    await p5.bus.publish(WAITLIST_EVENTS, "k", EventEnvelope(type=OFFER_CREATED, payload=payload))
    assert p5.wa.sent == []
    await p5.bus.publish(WAITLIST_EVENTS, "k", EventEnvelope(type=OFFER_EXPIRED, payload=payload))
    [m] = p5.wa.sent
    assert m.template == templates.WAITLIST_OFFER_EXPIRED and m.to == "+919800000001"
    # Incomplete payloads are ignored rather than retried forever.
    await p5.bus.publish(
        WAITLIST_EVENTS, "k", EventEnvelope(type=OFFER_EXPIRED, payload={"offer_id": "o2"})
    )
    assert len(p5.wa.sent) == 1


async def test_two_workers_deliver_each_reminder_once(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    appts = [await book(services, world, world.at(2, h)) for h in (9, 10, 17)]
    await p5.pump()
    p5.wa.drain()
    clock.now = max(a.slot_start for a in appts) - timedelta(hours=23)  # all 24 h ones due
    a, b = p5.worker(), p5.worker()
    out_a, out_b = await asyncio.gather(a.run_once(), b.run_once())
    reminders = [o for o in out_a + out_b if o.type == REMINDER_JOB]
    assert len(reminders) == 3 and all(o.status == JobStatus.DONE for o in reminders)
    assert len({o.job_id for o in reminders}) == 3
    assert len(p5.templates(templates.APPOINTMENT_REMINDER)) == 3


async def test_build_bus_subscribes_notifications_and_memory(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    bus = workers.build_bus(p5.ctx, small_llm=None)
    subs = {topic: [s.consumer for s in subs] for topic, subs in bus._subs.items()}
    assert subs[APPOINTMENT_EVENTS] == ["notifications", "memory-inference"]
    assert subs[WAITLIST_EVENTS] == ["notifications-waitlist"]
    assert subs[CONVERSATION_EVENTS] == ["memory-extractor"]


def test_fake_whatsapp_client_refused_when_deployed() -> None:
    prod = Settings(env="prod", jwt_secret="x" * 32, encryption_key="k")  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        workers.make_whatsapp_client(prod)
    assert workers.make_whatsapp_client(Settings(env="test")) is not None


def test_main_dispatches_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def fake_run(role: str, settings: Any = None) -> None:
        seen.append(role)

    monkeypatch.setattr(workers, "run", fake_run)
    monkeypatch.setattr(workers, "configure_logging", lambda: None)
    for role in workers.ROLES:
        assert workers.main([role]) == 0
    assert seen == ["scheduler", "dispatcher", "domain", "sync"]
    with pytest.raises(SystemExit):
        workers.main(["nope"])


@pytest.mark.parametrize("role", ["scheduler", "dispatcher", "domain"])
async def test_run_wires_each_role(
    role: str,
    sessions: async_sessionmaker[AsyncSession],
    app_runtime: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    async def sched_forever(self: SchedulerWorker, interval_s: float = 30.0) -> None:
        started.append("scheduler")

    async def disp_forever(self: OutboxDispatcher, interval_s: float = 1.0) -> None:
        started.append("dispatcher")

    monkeypatch.setattr(SchedulerWorker, "run_forever", sched_forever)
    monkeypatch.setattr(OutboxDispatcher, "run_forever", disp_forever)
    await workers.run(role)
    assert started == ["scheduler" if role == "scheduler" else "dispatcher"]
    if role == "scheduler":
        services = Services(sessions, None, None, None, None, None)  # type: ignore[arg-type]
        assert len(await jobs_of(services, FOLLOW_UP_SCAN_JOB)) == 1
