"""Phase 5 exit criteria: confirmation + reminder jobs on book, reminders cancelled on cancel and
reschedule, reminders delivered by the scheduler, idempotent on redelivery."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select, update

from app.appointments.models import Appointment, AppointmentStatus
from app.db import new_id
from app.events.envelope import APPOINTMENT_BOOKED, APPOINTMENT_EVENTS, EventEnvelope
from app.events.idempotency import run_once
from app.events.models import OutboxEvent
from app.notifications import templates
from app.notifications.consumer import NotificationConsumer
from app.notifications.service import REMINDER_JOB, reminder_key
from app.scheduler.models import JobStatus
from tests.helpers import Services, World
from tests.phase5_helpers import (
    Clock,
    book,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    jobs_of,
    reschedule,
)


async def test_booking_sends_confirmation_and_schedules_two_reminders(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()

    sent = p5.templates(templates.APPOINTMENT_CONFIRMED)
    assert len(sent) == 1
    msg = sent[0]
    assert msg.to == "+919800000001" and msg.channel_id == "100000000000001"
    assert msg.params[0] == "Asha" and msg.params[2] == "Dr. Anil Sharma"
    assert msg.params[4] == "Lotus Hospital"

    reminders = await jobs_of(services, REMINDER_JOB)
    assert [j.dedupe_key for j in reminders] == [
        reminder_key(appt.id, 24),
        reminder_key(appt.id, 2),
    ]
    assert [j.run_at for j in reminders] == [
        appt.slot_start - timedelta(hours=24),
        appt.slot_start - timedelta(hours=2),
    ]
    assert all(j.status == JobStatus.PENDING for j in reminders)


async def test_reminders_already_in_the_past_are_skipped(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    appt = await book(services, world, world.at(2, 9))
    clock.now = appt.slot_start - timedelta(hours=10)  # 24 h reminder is in the past
    await p5.pump()
    reminders = await jobs_of(services, REMINDER_JOB)
    assert [j.dedupe_key for j in reminders] == [reminder_key(appt.id, 2)]
    assert len(p5.templates(templates.APPOINTMENT_CONFIRMED)) == 1


async def test_reminder_lead_hours_preference_is_respected(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    await services.patients.set_consent(world.asha, True)
    await p5.ctx.memory.set_explicit(
        world.asha, "communication", "reminder_lead_hours", [48, 6], actor="test"
    )
    appt = await book(services, world, world.at(3, 9))
    await p5.pump()
    reminders = await jobs_of(services, REMINDER_JOB)
    assert [j.dedupe_key for j in reminders] == [
        reminder_key(appt.id, 48),
        reminder_key(appt.id, 6),
    ]


async def test_preference_ignored_without_consent(services: Services, world: World) -> None:
    p5 = build_phase5(services)
    await services.patients.set_consent(world.asha, True)
    await p5.ctx.memory.set_explicit(
        world.asha, "communication", "reminder_lead_hours", [48], actor="test"
    )
    await services.patients.set_consent(world.asha, False)
    appt = await book(services, world, world.at(3, 9))
    await p5.pump()
    keys = [j.dedupe_key for j in await jobs_of(services, REMINDER_JOB)]
    assert keys == [reminder_key(appt.id, 24), reminder_key(appt.id, 2)]


async def test_cancel_cancels_pending_reminders_and_sends_notice(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()
    await services.appointments.cancel(
        action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
    )
    await p5.pump()

    reminders = await jobs_of(services, REMINDER_JOB)
    assert len(reminders) == 2
    assert all(j.status == JobStatus.CANCELLED for j in reminders)
    notice = p5.templates(templates.APPOINTMENT_CANCELLED)
    assert len(notice) == 1 and notice[0].to == "+919800000001"


async def test_reschedule_moves_reminders_to_the_new_appointment(
    services: Services, world: World
) -> None:
    p5 = build_phase5(services)
    old = await book(services, world, world.at(2, 9))
    await p5.pump()
    new = await reschedule(services, world, old, world.at(3, 17))
    await p5.pump()

    by_key = {j.dedupe_key: j.status for j in await jobs_of(services, REMINDER_JOB)}
    assert by_key == {
        reminder_key(old.id, 24): JobStatus.CANCELLED,
        reminder_key(old.id, 2): JobStatus.CANCELLED,
        reminder_key(new.id, 24): JobStatus.PENDING,
        reminder_key(new.id, 2): JobStatus.PENDING,
    }
    # One confirmation per appointment; no "cancelled" template for a reschedule.
    assert len(p5.templates(templates.APPOINTMENT_CONFIRMED)) == 2
    assert p5.templates(templates.APPOINTMENT_CANCELLED) == []


async def test_redelivered_booked_event_is_handled_once(services: Services, world: World) -> None:
    p5 = build_phase5(services)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()
    async with services.sessions() as s:
        rows = list(await s.scalars(select(OutboxEvent)))
    envelope = next(
        EventEnvelope.model_validate(r.payload)
        for r in rows
        if (r.payload or {}).get("type") == APPOINTMENT_BOOKED
    )
    # Redelivery of the same event: processed_events stops the consumer.
    await p5.bus.publish(APPOINTMENT_EVENTS, str(world.sharma), envelope)
    assert len(p5.templates(templates.APPOINTMENT_CONFIRMED)) == 1
    # The same booking under a new event id (e.g. a replayed outbox row): dedupe keys hold.
    fresh = envelope.model_copy(update={"event_id": new_id()})
    handler = NotificationConsumer(p5.ctx.notifications).handle
    assert await run_once(services.sessions, fresh, "notifications", handler)
    assert {j.dedupe_key for j in await jobs_of(services, REMINDER_JOB)} == {
        reminder_key(appt.id, 24),
        reminder_key(appt.id, 2),
    }


async def test_scheduler_delivers_due_reminder_once(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()
    p5.wa.drain()

    clock.now = appt.slot_start - timedelta(hours=23)
    outcomes = await p5.worker().run_once()  # also runs the booking's reconcile job (no-op)
    assert [o.status for o in outcomes if o.type == REMINDER_JOB] == [JobStatus.DONE]
    sent = p5.templates(templates.APPOINTMENT_REMINDER)
    assert len(sent) == 1 and sent[0].to == "+919800000001"
    assert await p5.worker().run_once() == []  # nothing else due yet

    clock.now = appt.slot_start - timedelta(hours=1)
    assert [o.status for o in await p5.worker().run_once()] == [JobStatus.DONE]
    assert len(p5.templates(templates.APPOINTMENT_REMINDER)) == 2


async def test_reminder_for_cancelled_appointment_is_not_sent(
    services: Services, world: World
) -> None:
    """The cancel event has not been consumed yet, but the job re-checks the appointment."""
    clock = Clock()
    p5 = build_phase5(services, clock)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()
    async with services.sessions() as s:
        await s.execute(
            update(Appointment)
            .where(Appointment.id == appt.id)
            .values(status=AppointmentStatus.CANCELLED)
        )
        await s.commit()
    clock.now = appt.slot_start - timedelta(hours=23)
    outcomes = await p5.worker().run_once()
    assert [o.status for o in outcomes if o.type == REMINDER_JOB] == [JobStatus.DONE]
    assert p5.templates(templates.APPOINTMENT_REMINDER) == []


async def test_dependant_notifications_go_to_the_guardian(services: Services, world: World) -> None:
    p5 = build_phase5(services)
    mother = await services.patients.add_dependant(
        world.asha, name="Sunita Verma", relation="mother"
    )
    await book(services, world, world.at(2, 9), patient=mother.patient.id, booked_by=world.asha)
    await p5.pump()
    sent = p5.templates(templates.APPOINTMENT_CONFIRMED)
    assert len(sent) == 1
    assert sent[0].to == "+919800000001"
    assert sent[0].params[:2] == ["Asha", "Sunita Verma"]
