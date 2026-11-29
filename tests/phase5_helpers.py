"""Phase 5 test helpers: notification wiring on the fake WhatsApp client, a controllable clock,
and a fixture that isolates the global job-handler registry per test."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.appointments.service import AppointmentView
from app.channel.fake_client import FakeWhatsAppClient, SentMessage
from app.config import get_settings
from app.db import new_id, utcnow
from app.events.bus import InProcessEventBus
from app.events.relay import OutboxDispatcher
from app.notifications import consumer as notification_consumer
from app.scheduler import jobs
from app.scheduler.models import ScheduledJob
from app.scheduler.worker import SchedulerWorker
from app.workers import WorkerContext, build_context, register_jobs
from tests.helpers import Services, World


@pytest.fixture(autouse=True)
def isolated_job_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Job handlers are module-global; each test registers its own services' handlers."""
    monkeypatch.setattr(jobs, "_HANDLERS", {})
    yield


@dataclass
class Clock:
    now: datetime = field(default_factory=utcnow)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@dataclass
class Phase5:
    wa: FakeWhatsAppClient
    ctx: WorkerContext
    bus: InProcessEventBus
    dispatcher: OutboxDispatcher
    clock: Clock

    async def pump(self) -> int:
        """Deliver every pending outbox event to the notification consumer."""
        total = 0
        while n := await self.dispatcher.run_once():
            total += n
        return total

    def worker(self, **kw: object) -> SchedulerWorker:
        return SchedulerWorker(self.ctx.sessions, clock=self.clock, **kw)  # type: ignore[arg-type]

    def templates(self, name: str | None = None) -> list[SentMessage]:
        return [m for m in self.wa.sent if m.kind == "template" and name in (None, m.template)]


def build_phase5(services: Services, clock: Clock | None = None) -> Phase5:
    clock = clock or Clock()
    wa = FakeWhatsAppClient()
    ctx = build_context(
        get_settings(),
        services.sessions,
        services.redis,
        wa=wa,
        adapters=services.adapters,
        clock=clock,
    )
    register_jobs(ctx)
    bus = InProcessEventBus(services.sessions)
    notification_consumer.register(bus, ctx.notifications)
    return Phase5(wa, ctx, bus, OutboxDispatcher(services.sessions, bus), clock)


async def book(
    services: Services,
    world: World,
    start: datetime,
    *,
    patient: uuid.UUID | None = None,
    booked_by: uuid.UUID | None = None,
    doctor: uuid.UUID | None = None,
) -> AppointmentView:
    doctor = doctor or world.sharma
    who = patient or world.asha
    hold = await services.appointments.hold(doctor, start, hospital_scope=world.hospital_id)
    return await services.appointments.book(
        action_id=new_id(),
        patient_id=who,
        booked_by=booked_by or who,
        doctor_id=doctor,
        slot_start=start,
        lock_token=hold.token,
        hospital_scope=world.hospital_id,
    )


async def reschedule(
    services: Services, world: World, old: AppointmentView, start: datetime
) -> AppointmentView:
    hold = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    return await services.appointments.reschedule(
        action_id=new_id(),
        appointment_id=old.id,
        actor_id=old.booked_by,
        new_doctor_id=world.sharma,
        new_slot_start=start,
        lock_token=hold.token,
        hospital_scope=world.hospital_id,
    )


async def jobs_of(services: Services, job_type: str | None = None) -> list[ScheduledJob]:
    async with services.sessions() as s:
        stmt = select(ScheduledJob).order_by(ScheduledJob.run_at, ScheduledJob.id)
        if job_type is not None:
            stmt = stmt.where(ScheduledJob.type == job_type)
        return list(await s.scalars(stmt))
