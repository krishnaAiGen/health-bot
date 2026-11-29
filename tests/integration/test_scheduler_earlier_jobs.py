"""The job types queued by earlier phases run through the scheduler worker once registered by
`app.workers.register_jobs`: appointment.reconcile_held, appointment.complete_reschedule and
conversation.ended (→ outbox event committed with the job's DONE)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.service import RECONCILE_HELD_JOB, RESCHEDULE_RETRY_JOB
from app.db import new_id
from app.events.envelope import CONVERSATION_ENDED, CONVERSATION_EVENTS
from app.events.models import OutboxEvent
from app.integrations.base import AdapterError, PatientDTO, SlotDTO
from app.memory.service import CONVERSATION_ENDED_JOB
from app.scheduler.jobs import registered_types
from app.scheduler.models import JobStatus, ScheduledJob
from tests.helpers import Services, World
from tests.phase5_helpers import (
    Clock,
    book,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    jobs_of,
    reschedule,
)


class CancelFails:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.fail_cancel = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        return str(await self.inner.book(slot, patient, idem_key))

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        if self.fail_cancel:
            raise AdapterError("down")
        await self.inner.cancel(external_ref, idem_key)


async def test_all_job_types_are_registered(services: Services, world: World) -> None:
    build_phase5(services)
    assert {
        RECONCILE_HELD_JOB,
        RESCHEDULE_RETRY_JOB,
        CONVERSATION_ENDED_JOB,
        "notification.reminder",
        "notification.follow_up_scan",
        "notification.follow_up",
    } <= registered_types()


async def test_reconcile_held_runs_through_the_worker(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    start = world.at(1, 9)
    async with services.sessions() as s:
        row = Appointment(
            id=new_id(),
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            hospital_id=world.hospital_id,
            slot_start=start,
            slot_end=start + timedelta(minutes=30),
            status=AppointmentStatus.HELD,
            action_id=new_id(),
        )
        s.add(row)
        s.add(
            ScheduledJob(
                id=new_id(),
                type=RECONCILE_HELD_JOB,
                payload={"appointment_id": str(row.id)},
                run_at=clock.now - timedelta(seconds=1),
                dedupe_key=f"reconcile:{row.id}",
            )
        )
        await s.commit()

    [outcome] = await p5.worker().run_once()
    assert outcome.type == RECONCILE_HELD_JOB and outcome.status == JobStatus.DONE
    view = await services.appointments.get_unscoped(row.id)
    assert view.status == AppointmentStatus.CONFIRMED


async def test_complete_reschedule_retries_through_the_worker(
    services: Services, world: World
) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    old = await book(services, world, world.at(2, 9))
    adapter = CancelFails(await services.adapters.get(world.hospital_id))
    services.adapters.override(world.hospital_id, adapter)
    new = await reschedule(services, world, old, world.at(3, 17))
    assert new.old_cancel_pending

    clock.advance(minutes=2)
    outcomes = await p5.worker().run_once()
    [retry] = [o for o in outcomes if o.type == RESCHEDULE_RETRY_JOB]
    assert retry.status == JobStatus.PENDING and retry.attempts == 1  # hospital still down
    assert (await services.appointments.get_unscoped(old.id)).status == (
        AppointmentStatus.CONFIRMED
    )

    adapter.fail_cancel = False
    clock.advance(hours=1)
    outcomes = await p5.worker().run_once()
    [retry] = [o for o in outcomes if o.type == RESCHEDULE_RETRY_JOB]
    assert retry.status == JobStatus.DONE
    assert (await services.appointments.get_unscoped(old.id)).status == (
        AppointmentStatus.RESCHEDULED
    )
    [job] = await jobs_of(services, RESCHEDULE_RETRY_JOB)
    assert job.status == JobStatus.DONE and job.attempts == 1


async def test_conversation_ended_job_emits_outbox_event(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    await services.patients.set_consent(world.asha, True)
    thread = f"100000000000001:{'+919800000001'}"
    await p5.ctx.memory.schedule_conversation_end(
        patient_id=world.asha,
        thread_id=thread,
        channel_id="100000000000001",
        phone="+919800000001",
        started_at=None,
        idle_s=60,
    )
    assert await p5.worker().run_once() == []  # not idle long enough yet

    clock.advance(minutes=2)
    [outcome] = await p5.worker().run_once()
    assert outcome.type == CONVERSATION_ENDED_JOB and outcome.status == JobStatus.DONE
    async with services.sessions() as s:
        rows = list(await s.scalars(select(OutboxEvent)))
    assert len(rows) == 1
    assert rows[0].topic == CONVERSATION_EVENTS
    assert rows[0].payload is not None
    assert rows[0].payload["type"] == CONVERSATION_ENDED
    assert rows[0].payload["payload"]["thread_id"] == thread
