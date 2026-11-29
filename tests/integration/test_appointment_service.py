"""AppointmentService (PRD 7.1). Exit criteria for phase 2 live here and in test_outbox.py."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from app.appointments.locks import SlotLocks, lock_key
from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.ranking import PrefEntry, Profile
from app.appointments.service import AppointmentView
from app.db import new_id
from app.errors import (
    HospitalUnavailable,
    InvalidState,
    NotFound,
    PermissionDenied,
    SlotUnavailable,
)
from app.events.envelope import (
    APPOINTMENT_BOOKED,
    APPOINTMENT_CANCELLED,
    APPOINTMENT_RESCHEDULED,
    SLOT_FREED,
)
from app.events.models import OutboxEvent
from app.integrations.base import AdapterError, PatientDTO, SlotDTO
from app.patients.models import PatientRelation
from app.scheduler.models import ScheduledJob
from tests.helpers import Services, World


async def book(
    services: Services,
    world: World,
    start: datetime,
    *,
    patient: uuid.UUID | None = None,
    doctor: uuid.UUID | None = None,
    action: uuid.UUID | None = None,
) -> AppointmentView:
    doctor = doctor or world.sharma
    who = patient or world.asha
    hold = await services.appointments.hold(doctor, start, hospital_scope=world.hospital_id)
    return await services.appointments.book(
        action_id=action or new_id(),
        patient_id=who,
        booked_by=who,
        doctor_id=doctor,
        slot_start=start,
        lock_token=hold.token,
        hospital_scope=world.hospital_id,
    )


async def outbox_types(services: Services) -> list[str]:
    async with services.sessions() as s:
        rows = await s.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))
        return [str((r.payload or {})["type"]) for r in rows]


async def active_count(services: Services, doctor: uuid.UUID, start: datetime) -> int:
    async with services.sessions() as s:
        n = await s.scalar(
            select(func.count())
            .select_from(Appointment)
            .where(
                Appointment.doctor_id == doctor,
                Appointment.slot_start == start,
                Appointment.status == AppointmentStatus.CONFIRMED,
            )
        )
    return int(n or 0)


async def jobs(services: Services) -> list[ScheduledJob]:
    async with services.sessions() as s:
        return list(await s.scalars(select(ScheduledJob).order_by(ScheduledJob.run_at)))


class Failing:
    """Delegates to the real adapter; book and/or cancel can be made to fail."""

    def __init__(self, inner: Any, *, fail_cancel: bool = True, fail_book: bool = False) -> None:
        self.inner = inner
        self.fail_cancel = fail_cancel
        self.fail_book = fail_book

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        if self.fail_book:
            raise AdapterError("down")
        return str(await self.inner.book(slot, patient, idem_key))

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        if self.fail_cancel:
            raise AdapterError("down")
        await self.inner.cancel(external_ref, idem_key)


async def failing(services: Services, world: World, **kw: bool) -> Failing:
    f = Failing(await services.adapters.get(world.hospital_id), **kw)
    services.adapters.override(world.hospital_id, f)
    return f


# --------------------------------------------------------------------------- availability


async def test_available_slots_top3_with_more_count(services: Services, world: World) -> None:
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=world.hospital_id
    )
    assert len(r.slots) == 3 and r.more_available == 3
    assert [s.start for s in r.slots] == sorted(s.start for s in r.slots)


async def test_time_of_day_filter_uses_local_time(services: Services, world: World) -> None:
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, time_of_day="evening"
    )
    assert [s.start for s in r.slots] == [world.at(0, 17), world.at(0, 17, 30), world.at(0, 18)]


async def test_profile_ranking_prefers_evening(services: Services, world: World) -> None:
    p = Profile([PrefEntry("preferred_time_window", {"start": "17:00", "end": "20:00"}, 0.7)])
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, profile=p
    )
    assert r.slots[0].start == world.at(0, 17)


async def test_held_and_booked_slots_are_hidden(services: Services, world: World) -> None:
    await services.appointments.hold(world.sharma, world.at(0, 9), hospital_scope=None)
    await book(services, world, world.at(0, 9, 30))
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, limit=10
    )
    starts = {s.start for s in r.slots}
    assert world.at(0, 9) not in starts and world.at(0, 9, 30) not in starts
    assert len(starts) == 4


async def test_multi_day_cache_miss_is_one_adapter_call(services: Services, world: World) -> None:
    calls: list[tuple[object, object]] = []
    inner = await services.adapters.get(world.hospital_id)

    class Counting(Failing):
        async def get_slots(self, ext: str, start: Any, end: Any) -> list[SlotDTO]:
            calls.append((start, end))
            return list(await inner.get_slots(ext, start, end))

    services.adapters.override(world.hospital_id, Counting(inner, fail_cancel=False))
    day3 = world.day1 + timedelta(days=2)
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, day3, hospital_scope=None, limit=50
    )
    assert len(r.slots) == 18 and calls == [(world.day1, day3)]
    await services.appointments.get_available_slots(
        world.sharma, world.day1, day3, hospital_scope=None
    )
    assert len(calls) == 1  # all three days now cached
    assert await services.redis.exists(f"slots:{world.sharma}:{world.day1.isoformat()}")


async def test_doctor_outside_hospital_scope_is_not_found(services: Services, world: World) -> None:
    """An LLM-supplied doctor id from another hospital never reaches that hospital."""
    with pytest.raises(NotFound):
        await services.appointments.get_available_slots(
            world.iyer, world.day1, world.day1, hospital_scope=world.hospital_id
        )
    with pytest.raises(NotFound):
        await services.appointments.hold(
            world.iyer, world.at(0, 9), hospital_scope=world.hospital_id
        )
    token = await SlotLocks(services.redis).hold(world.iyer, world.at(0, 9), 60)
    with pytest.raises(NotFound):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.iyer,
            slot_start=world.at(0, 9),
            lock_token=token,
            hospital_scope=world.hospital_id,
        )


async def test_inactive_doctor_cannot_be_booked(services: Services, world: World) -> None:
    from app.hospitals.models import Doctor

    async with services.sessions() as s:
        await s.execute(update(Doctor).where(Doctor.id == world.nair).values(active=False))
        await s.commit()
    with pytest.raises(NotFound):
        await services.appointments.hold(world.nair, world.at(0, 9), hospital_scope=None)


# --------------------------------------------------------------------------- book


async def test_book_confirms_emits_event_and_releases_hold(
    services: Services, world: World
) -> None:
    start = world.at(0, 9)
    appt = await book(services, world, start)
    assert appt.status == AppointmentStatus.CONFIRMED
    assert await services.redis.get(lock_key(world.sharma, start)) is None
    assert await outbox_types(services) == [APPOINTMENT_BOOKED]
    async with services.sessions() as s:
        row = await s.get(Appointment, appt.id)
    assert row is not None and row.external_ref and row.external_ref.startswith("MOCK-")
    assert [j.type for j in await jobs(services)] == ["appointment.reconcile_held"]


async def test_book_is_idempotent_per_action_id(services: Services, world: World) -> None:
    action = new_id()
    first = await book(services, world, world.at(0, 9), action=action)
    hold2 = await services.appointments.hold(world.sharma, world.at(0, 10), hospital_scope=None)
    again = await services.appointments.book(
        action_id=action,
        patient_id=world.asha,
        booked_by=world.asha,
        doctor_id=world.sharma,
        slot_start=world.at(0, 10),
        lock_token=hold2.token,
        hospital_scope=None,
    )
    assert again.id == first.id
    assert await outbox_types(services) == [APPOINTMENT_BOOKED]


async def test_replay_by_another_patient_is_denied(services: Services, world: World) -> None:
    action = new_id()
    await book(services, world, world.at(0, 9), action=action)
    with pytest.raises(PermissionDenied):
        await services.appointments.book(
            action_id=action,
            patient_id=world.rahul,
            booked_by=world.rahul,
            doctor_id=world.sharma,
            slot_start=world.at(0, 9),
            lock_token="x",
            hospital_scope=None,
        )


async def test_crash_after_hospital_booking_is_finished_by_replay(
    services: Services, world: World
) -> None:
    """The hospital booked it but the reply was lost (timeout): the row stays HELD and a replay
    of the same action finishes it with the same idempotency key."""
    from app.errors import BookingPending

    start, action = world.at(0, 9), new_id()
    adapter = await failing(services, world, fail_cancel=False, fail_book=True)
    with pytest.raises(BookingPending):
        await book(services, world, start, action=action)
    async with services.sessions() as s:
        status = await s.scalar(select(Appointment.status).where(Appointment.action_id == action))
    assert status == AppointmentStatus.HELD  # still guards the slot
    adapter.fail_book = False
    await adapter.inner.book(
        SlotDTO(doctor_external_id="D-SHARMA", start=start, end=start + timedelta(minutes=30)),
        PatientDTO(id=world.asha),
        str(action),
    )
    again = await services.appointments.book(
        action_id=action,
        patient_id=world.asha,
        booked_by=world.asha,
        doctor_id=world.sharma,
        slot_start=start,
        lock_token="whatever",
        hospital_scope=None,
    )
    assert again.status == AppointmentStatus.CONFIRMED
    assert await active_count(services, world.sharma, start) == 1


async def test_reconcile_job_finishes_a_held_row(services: Services, world: World) -> None:
    start, action = world.at(0, 9), new_id()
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
            action_id=action,
        )
        s.add(row)
        await s.commit()
    await services.appointments.reconcile_held(row.id)
    assert (await services.appointments.get_unscoped(row.id)).status == AppointmentStatus.CONFIRMED
    await services.appointments.reconcile_held(row.id)  # no-op
    assert await outbox_types(services) == [APPOINTMENT_BOOKED]


async def test_hospital_timeout_on_book_keeps_slot_held_for_reconcile(
    services: Services, world: World
) -> None:
    """Code review: a timeout may hide a booking the hospital made, so the slot stays HELD and
    the reconcile job is pulled forward instead of the row being cancelled."""
    from app.errors import BookingPending

    await failing(services, world, fail_cancel=False, fail_book=True)
    with pytest.raises(BookingPending):
        await book(services, world, world.at(0, 9))
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, limit=10
    )
    assert world.at(0, 9) not in {s.start for s in r.slots}
    reconcile = [j for j in await jobs(services) if j.type == "appointment.reconcile_held"]
    assert len(reconcile) == 1 and reconcile[0].run_at is not None


async def test_hospital_refusal_on_book_frees_the_slot(services: Services, world: World) -> None:
    from app.integrations.base import AdapterRejected

    adapter = await failing(services, world, fail_cancel=False)

    async def refuse(slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        raise AdapterRejected("400")

    adapter.book = refuse  # type: ignore[method-assign]
    with pytest.raises(HospitalUnavailable):
        await book(services, world, world.at(0, 9))
    assert await active_count(services, world.sharma, world.at(0, 9)) == 0
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, limit=10
    )
    assert world.at(0, 9) in {s.start for s in r.slots}


async def test_book_with_foreign_hold_is_rejected(services: Services, world: World) -> None:
    start = world.at(0, 9)
    await services.appointments.hold(world.sharma, start, hospital_scope=None)
    with pytest.raises(SlotUnavailable):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.rahul,
            booked_by=world.rahul,
            doctor_id=world.sharma,
            slot_start=start,
            lock_token="not-mine",
            hospital_scope=None,
        )


async def test_book_in_the_past_is_rejected(services: Services, world: World) -> None:
    past = world.at(-1, 9)
    token = await SlotLocks(services.redis).hold(world.sharma, past, 60)
    with pytest.raises(SlotUnavailable):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=past,
            lock_token=token,
            hospital_scope=None,
        )


async def test_book_for_unrelated_patient_is_denied(services: Services, world: World) -> None:
    hold = await services.appointments.hold(world.sharma, world.at(0, 9), hospital_scope=None)
    with pytest.raises(PermissionDenied):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.rahul,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=world.at(0, 9),
            lock_token=hold.token,
            hospital_scope=None,
        )


async def test_book_for_dependant_records_booker(services: Services, world: World) -> None:
    mom = await services.patients.add_dependant(world.asha, name="Sunita", relation="mother")
    hold = await services.appointments.hold(world.sharma, world.at(0, 9), hospital_scope=None)
    appt = await services.appointments.book(
        action_id=new_id(),
        patient_id=mom.patient.id,
        booked_by=world.asha,
        doctor_id=world.sharma,
        slot_start=world.at(0, 9),
        lock_token=hold.token,
        hospital_scope=None,
    )
    assert appt.patient_id == mom.patient.id and appt.booked_by == world.asha
    listed = await services.appointments.list_upcoming(world.asha)
    assert [a.person_label for a in listed] == ["Sunita (mother)"]
    assert await services.appointments.list_upcoming(world.asha, include_family=False) == []


# --------------------------------------------------------------------------- concurrency (exit)


async def test_two_concurrent_hold_and_book_yield_exactly_one_confirmed(
    services: Services, world: World
) -> None:
    start = world.at(1, 17)
    results = await asyncio.gather(
        book(services, world, start, patient=world.asha),
        book(services, world, start, patient=world.rahul),
        return_exceptions=True,
    )
    assert sum(1 for r in results if isinstance(r, SlotUnavailable)) == 1
    assert await active_count(services, world.sharma, start) == 1


async def test_concurrent_books_with_both_tokens_still_yield_one(
    services: Services, world: World
) -> None:
    """Even if the Redis hold is lost (expiry, failover) and two patients both hold tokens,
    the HELD row under uq_active_slot lets exactly one through."""
    start = world.at(1, 17, 30)
    h1 = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    await services.redis.delete(lock_key(world.sharma, start))
    h2 = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    await services.redis.delete(lock_key(world.sharma, start))

    async def go(patient: uuid.UUID, token: str) -> AppointmentView:
        return await services.appointments.book(
            action_id=new_id(),
            patient_id=patient,
            booked_by=patient,
            doctor_id=world.sharma,
            slot_start=start,
            lock_token=token,
            hospital_scope=None,
        )

    results = await asyncio.gather(
        go(world.asha, h1.token), go(world.rahul, h2.token), return_exceptions=True
    )
    assert sum(1 for r in results if isinstance(r, SlotUnavailable)) == 1, results
    assert await active_count(services, world.sharma, start) == 1


async def test_unique_index_rejects_forced_duplicate(services: Services, world: World) -> None:
    start = world.at(0, 9)
    await book(services, world, start)
    async with services.sessions() as s:
        s.add(
            Appointment(
                patient_id=world.rahul,
                booked_by=world.rahul,
                doctor_id=world.sharma,
                hospital_id=world.hospital_id,
                slot_start=start,
                slot_end=start + timedelta(minutes=30),
                status=AppointmentStatus.CONFIRMED,
                action_id=new_id(),
            )
        )
        with pytest.raises(IntegrityError, match="uq_active_slot"):
            await s.commit()


# --------------------------------------------------------------------------- cancel


async def test_cancel_checks_ownership_and_emits_slot_freed(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9))
    with pytest.raises(NotFound):  # other patients' appointments look like "not found"
        await services.appointments.cancel(
            action_id=new_id(), appointment_id=appt.id, actor_id=world.rahul, hospital_scope=None
        )
    done = await services.appointments.cancel(
        action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
    )
    assert done.status == AppointmentStatus.CANCELLED
    again = await services.appointments.cancel(
        action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
    )
    assert again.status == AppointmentStatus.CANCELLED
    assert await outbox_types(services) == [APPOINTMENT_BOOKED, APPOINTMENT_CANCELLED, SLOT_FREED]
    r = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, limit=10
    )
    assert world.at(0, 9) in {s.start for s in r.slots}  # slot back in the pool


async def test_cancel_outside_hospital_scope_is_not_found(services: Services, world: World) -> None:
    appt = await book(services, world, world.at(0, 9))
    with pytest.raises(NotFound):
        await services.appointments.cancel(
            action_id=new_id(),
            appointment_id=appt.id,
            actor_id=world.asha,
            hospital_scope=world.other_hospital_id,
        )


async def test_guardian_can_cancel_dependant_until_unlinked(
    services: Services, world: World
) -> None:
    mom = await services.patients.add_dependant(world.asha, name="Sunita", relation="mother")
    for start in (world.at(0, 9), world.at(0, 10)):
        hold = await services.appointments.hold(world.sharma, start, hospital_scope=None)
        await services.appointments.book(
            action_id=new_id(),
            patient_id=mom.patient.id,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=start,
            lock_token=hold.token,
            hospital_scope=None,
        )
    first, second = await services.appointments.list_upcoming(world.asha)
    done = await services.appointments.cancel(
        action_id=new_id(), appointment_id=first.id, actor_id=world.asha, hospital_scope=None
    )
    assert done.status == AppointmentStatus.CANCELLED
    async with services.sessions() as s:
        await s.execute(delete(PatientRelation))
        await s.commit()
    with pytest.raises(NotFound):  # booked_by alone grants nothing
        await services.appointments.cancel(
            action_id=new_id(), appointment_id=second.id, actor_id=world.asha, hospital_scope=None
        )


async def test_cancel_when_hospital_down_changes_nothing(services: Services, world: World) -> None:
    appt = await book(services, world, world.at(0, 9))
    await failing(services, world)
    with pytest.raises(HospitalUnavailable):
        await services.appointments.cancel(
            action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
        )
    assert (await services.appointments.get_unscoped(appt.id)).status == AppointmentStatus.CONFIRMED


async def test_concurrent_change_of_one_appointment_is_refused(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9))
    await services.redis.set(f"lock:appt:{appt.id}", "someone", ex=60)
    with pytest.raises(InvalidState):
        await services.appointments.cancel(
            action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
        )


# --------------------------------------------------------------------------- reschedule


async def reschedule(
    services: Services,
    world: World,
    old: AppointmentView,
    start: datetime,
    action: uuid.UUID | None = None,
) -> AppointmentView:
    hold = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    return await services.appointments.reschedule(
        action_id=action or new_id(),
        appointment_id=old.id,
        actor_id=world.asha,
        new_doctor_id=world.sharma,
        new_slot_start=start,
        lock_token=hold.token,
        hospital_scope=world.hospital_id,
    )


async def test_reschedule_books_new_then_marks_old(services: Services, world: World) -> None:
    old = await book(services, world, world.at(2, 9))
    new = await reschedule(services, world, old, world.at(0, 17))
    assert new.status == AppointmentStatus.CONFIRMED and not new.old_cancel_pending
    old_now = await services.appointments.get_unscoped(old.id)
    assert old_now.status == AppointmentStatus.RESCHEDULED and old_now.rescheduled_to == new.id
    assert await outbox_types(services) == [
        APPOINTMENT_BOOKED,
        APPOINTMENT_BOOKED,
        APPOINTMENT_RESCHEDULED,
        SLOT_FREED,
    ]
    assert [a.id for a in await services.appointments.list_upcoming(world.asha)] == [new.id]


async def test_reschedule_survives_hospital_cancel_failure(
    services: Services, world: World
) -> None:
    """PRD 12: if hospital cancel fails, the new appointment still exists and a retry job is
    queued; the retry later completes the reschedule."""
    old = await book(services, world, world.at(2, 9))
    adapter = await failing(services, world)
    action = new_id()
    new = await reschedule(services, world, old, world.at(0, 17), action)
    assert new.old_cancel_pending and new.status == AppointmentStatus.CONFIRMED
    old_now = await services.appointments.get_unscoped(old.id)
    assert old_now.status == AppointmentStatus.CONFIRMED and old_now.rescheduled_to == new.id
    retry = [j for j in await jobs(services) if j.type == "appointment.complete_reschedule"]
    assert len(retry) == 1 and retry[0].dedupe_key == f"reschedule:{old.id}"
    # Only the new appointment is listed while the old cancel is pending.
    assert [a.id for a in await services.appointments.list_upcoming(world.asha)] == [new.id]

    again = await reschedule(services, world, old, world.at(0, 17, 30), action)
    assert again.id == new.id and again.old_cancel_pending  # replay, no second booking

    with pytest.raises(HospitalUnavailable):
        await services.appointments.complete_reschedule(old.id, action)
    adapter.fail_cancel = False
    await services.appointments.complete_reschedule(old.id, action)
    assert (
        await services.appointments.get_unscoped(old.id)
    ).status == AppointmentStatus.RESCHEDULED
    await services.appointments.complete_reschedule(old.id, action)  # idempotent
    assert (await outbox_types(services)).count(SLOT_FREED) == 1


async def test_retry_job_after_patient_cancelled_old_does_nothing(
    services: Services, world: World
) -> None:
    old = await book(services, world, world.at(2, 9))
    adapter = await failing(services, world)
    action = new_id()
    await reschedule(services, world, old, world.at(0, 17), action)
    adapter.fail_cancel = False
    await services.appointments.cancel(
        action_id=new_id(), appointment_id=old.id, actor_id=world.asha, hospital_scope=None
    )
    await services.appointments.complete_reschedule(old.id, action)
    assert (await services.appointments.get_unscoped(old.id)).status == AppointmentStatus.CANCELLED
    assert (await outbox_types(services)).count(SLOT_FREED) == 1


async def test_retry_job_keeps_old_if_new_was_cancelled(services: Services, world: World) -> None:
    """FR-6: never leave the patient with no appointment."""
    old = await book(services, world, world.at(2, 9))
    adapter = await failing(services, world)
    action = new_id()
    new = await reschedule(services, world, old, world.at(0, 17), action)
    adapter.fail_cancel = False
    await services.appointments.cancel(
        action_id=new_id(), appointment_id=new.id, actor_id=world.asha, hospital_scope=None
    )
    await services.appointments.complete_reschedule(old.id, action)
    kept = await services.appointments.get_unscoped(old.id)
    assert kept.status == AppointmentStatus.CONFIRMED and kept.rescheduled_to is None
    assert [a.id for a in await services.appointments.list_upcoming(world.asha)] == [old.id]


async def test_reschedule_to_taken_slot_keeps_old(services: Services, world: World) -> None:
    old = await book(services, world, world.at(2, 9))
    await book(services, world, world.at(0, 17), patient=world.rahul)
    with pytest.raises(SlotUnavailable):
        await services.appointments.hold(world.sharma, world.at(0, 17), hospital_scope=None)
    assert (await services.appointments.get_unscoped(old.id)).status == AppointmentStatus.CONFIRMED


async def test_cannot_reschedule_cancelled(services: Services, world: World) -> None:
    old = await book(services, world, world.at(2, 9))
    await services.appointments.cancel(
        action_id=new_id(), appointment_id=old.id, actor_id=world.asha, hospital_scope=None
    )
    with pytest.raises(InvalidState):
        await reschedule(services, world, old, world.at(0, 17))
