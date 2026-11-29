"""Waitlist consumer on `appointment-events` and the `offer.expire` job handler.

- `slot.freed` → offer the slot to the next waitlist candidate (PRD 7.2). appointment-events
  are keyed by doctor_id and the dispatcher is serial per key, so one doctor's freed slots are
  handled in order.
- `appointment.cancelled` / `appointment.rescheduled` → an ACTIVE entry for that appointment
  expires (its "current appointment" is gone).

Redelivery is safe: the bus runs this consumer once per event (`processed_events`), and
`offer_next` returns the existing PENDING offer for a slot instead of making a second one."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.bus import InProcessEventBus
from app.events.envelope import (
    APPOINTMENT_CANCELLED,
    APPOINTMENT_EVENTS,
    APPOINTMENT_RESCHEDULED,
    SLOT_FREED,
    EventEnvelope,
)
from app.scheduler.jobs import register_job
from app.waitlist.service import OFFER_EXPIRE_JOB, WaitlistService

CONSUMER = "waitlist"
TYPES = {SLOT_FREED, APPOINTMENT_CANCELLED, APPOINTMENT_RESCHEDULED}


class WaitlistConsumer:
    def __init__(self, waitlist: WaitlistService) -> None:
        self.waitlist = waitlist

    async def handle(self, env: EventEnvelope, session: AsyncSession) -> None:
        p = env.payload
        if env.type == SLOT_FREED:
            await self.waitlist.on_slot_freed(
                uuid.UUID(str(p["doctor_id"])), datetime.fromisoformat(str(p["slot_start"]))
            )
        elif env.type in (APPOINTMENT_CANCELLED, APPOINTMENT_RESCHEDULED):
            await self.waitlist.on_appointment_gone(uuid.UUID(str(p["appointment_id"])))

    async def expire_job(self, payload: dict[str, Any], session: AsyncSession) -> None:
        await self.waitlist.expire(uuid.UUID(str(payload["offer_id"])))


def register(bus: InProcessEventBus, waitlist: WaitlistService) -> WaitlistConsumer:
    consumer = WaitlistConsumer(waitlist)
    bus.subscribe(APPOINTMENT_EVENTS, CONSUMER, consumer.handle, types=TYPES)
    return consumer


def register_jobs(waitlist: WaitlistService) -> None:
    register_job(OFFER_EXPIRE_JOB, WaitlistConsumer(waitlist).expire_job)
