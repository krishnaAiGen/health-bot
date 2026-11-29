"""Notification consumers on the event bus and the notification job handlers.

- `appointment-events`: booked → confirmation + reminder jobs; cancelled / rescheduled (the old
  appointment) → reminder jobs CANCELLED + notice. `slot.freed` belongs to the waitlist.
- `waitlist-events` (emitted by phase 6): `offer.created` is a deliberate no-op, because the
  Waitlist service sends the `waitlist_offer` template with its Accept/Decline buttons itself
  (PRD 7.2 step 3); `offer.expired` sends `waitlist_offer_expired`.

Redelivery is safe: the bus runs each consumer once per event (`processed_events`) and the
reminder / follow-up jobs carry dedupe keys."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.bus import InProcessEventBus
from app.events.envelope import (
    APPOINTMENT_BOOKED,
    APPOINTMENT_CANCELLED,
    APPOINTMENT_EVENTS,
    APPOINTMENT_RESCHEDULED,
    WAITLIST_EVENTS,
    EventEnvelope,
)
from app.notifications.service import (
    FOLLOW_UP_JOB,
    FOLLOW_UP_SCAN_JOB,
    REMINDER_JOB,
    NotificationService,
)
from app.scheduler.jobs import register_job

OFFER_CREATED = "offer.created"
OFFER_EXPIRED = "offer.expired"

APPOINTMENT_TYPES = {APPOINTMENT_BOOKED, APPOINTMENT_CANCELLED, APPOINTMENT_RESCHEDULED}
WAITLIST_TYPES = {OFFER_CREATED, OFFER_EXPIRED}


class NotificationConsumer:
    consumer = "notifications"
    waitlist_consumer = "notifications-waitlist"

    def __init__(self, notifications: NotificationService) -> None:
        self.notifications = notifications

    async def handle(self, env: EventEnvelope, session: AsyncSession) -> None:
        n = self.notifications
        if env.type == APPOINTMENT_BOOKED:
            await n.on_booked(env.payload, session)
        elif env.type == APPOINTMENT_CANCELLED:
            await n.on_cancelled(env.payload, session)
        elif env.type == APPOINTMENT_RESCHEDULED:
            await n.on_rescheduled(env.payload, session)

    async def handle_waitlist(self, env: EventEnvelope, session: AsyncSession) -> None:
        if env.type == OFFER_EXPIRED:
            await self.notifications.on_offer_expired(env.payload, session)
        # OFFER_CREATED: the Waitlist service already sent the offer template with buttons.


def register(bus: InProcessEventBus, notifications: NotificationService) -> NotificationConsumer:
    consumer = NotificationConsumer(notifications)
    bus.subscribe(APPOINTMENT_EVENTS, consumer.consumer, consumer.handle, types=APPOINTMENT_TYPES)
    bus.subscribe(
        WAITLIST_EVENTS, consumer.waitlist_consumer, consumer.handle_waitlist, types=WAITLIST_TYPES
    )
    return consumer


def register_jobs(notifications: NotificationService) -> None:
    register_job(REMINDER_JOB, notifications.send_reminder)
    register_job(FOLLOW_UP_SCAN_JOB, notifications.scan_follow_ups)
    register_job(FOLLOW_UP_JOB, notifications.send_follow_up)
