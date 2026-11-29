"""AppointmentService edge cases: validation, adapter failures, replays and races (PRD 7.1)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.service import MAX_RANGE_DAYS, AppointmentView
from app.db import new_id
from app.errors import (
    HospitalUnavailable,
    InvalidState,
    NotFound,
    SlotUnavailable,
    ValidationFailed,
)
from app.events.envelope import APPOINTMENT_RESCHEDULED, SLOT_FREED
from app.events.models import OutboxEvent
from app.integrations.base import AdapterError, PatientDTO, SlotDTO
from app.integrations.slot_cache import SlotCache
from app.scheduler.models import ScheduledJob
from tests.helpers import Services, World


class Wrapped:
    """Delegates to the real adapter; individual calls can be replaced per test."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.on_get_slots: Any = None
        self.on_book: Any = None
        self.on_cancel: Any = None
        self.get_slots_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def get_slots(self, ext: str, start: Any, end: Any) -> list[SlotDTO]:
        self.get_slots_calls += 1
        if self.on_get_slots:
            await self.on_get_slots()
        return list(await self.inner.get_slots(ext, start, end))

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        if self.on_book:
            await self.on_book()
        return str(await self.inner.book(slot, patient, idem_key))

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        if self.on_cancel:
            await self.on_cancel()
        await self.inner.cancel(external_ref, idem_key)


async def wrap(services: Services, world: World) -> Wrapped:
    w = Wrapped(await services.adapters.get(world.hospital_id))
    services.adapters.override(world.hospital_id, w)
    return w


async def raise_adapter_error() -> None:
    raise AdapterError("down")  # ambiguous (timeout / 5xx): the hospital may have booked it


async def raise_adapter_rejected() -> None:
    from app.integrations.base import AdapterRejected

    raise AdapterRejected("400")  # the hospital refused: definitely not booked


async def book(
    services: Services,
    world: World,
    start: datetime,
    *,
    patient: uuid.UUID | None = None,
    action: uuid.UUID | None = None,
    reason: str | None = None,
) -> AppointmentView:
    who = patient or world.asha
    hold = await services.appointments.hold(world.sharma, start, hospital_scope=world.hospital_id)
    return await services.appointments.book(
        action_id=action or new_id(),
        patient_id=who,
        booked_by=who,
        doctor_id=world.sharma,
        slot_start=start,
        lock_token=hold.token,
        hospital_scope=world.hospital_id,
        reason=reason,
    )


async def row(services: Services, appt_id: uuid.UUID) -> Appointment:
    async with services.sessions() as s:
        a = await s.get(Appointment, appt_id)
    assert a is not None
    return a


async def set_status(services: Services, appt_id: uuid.UUID, status: AppointmentStatus) -> None:
    async with services.sessions() as s:
        await s.execute(update(Appointment).where(Appointment.id == appt_id).values(status=status))
        await s.commit()


async def event_types(services: Services) -> list[str]:
    async with services.sessions() as s:
        rows = await s.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))
        return [str((r.payload or {})["type"]) for r in rows]


# --------------------------------------------------------------------------- reads


async def test_naive_datetime_is_rejected(services: Services, world: World) -> None:
    naive = world.at(0, 9).replace(tzinfo=None)
    with pytest.raises(ValidationFailed, match="timezone"):
        await services.appointments.find_slot(world.sharma, naive, hospital_scope=None)


async def test_reversed_date_range_is_swapped(services: Services, world: World) -> None:
    d0, d1 = world.day1, world.day1 + timedelta(days=1)
    forward = await services.appointments.get_available_slots(
        world.sharma, d0, d1, hospital_scope=None, limit=50
    )
    backward = await services.appointments.get_available_slots(
        world.sharma, d1, d0, hospital_scope=None, limit=50
    )
    assert [s.start for s in backward.slots] == [s.start for s in forward.slots]
    assert len(forward.slots) == 12


async def test_date_range_is_capped_at_max_range_days(services: Services, world: World) -> None:
    adapter = await wrap(services, world)
    calls: list[tuple[Any, Any]] = []
    real = adapter.inner.get_slots

    async def spy(ext: str, start: Any, end: Any) -> list[SlotDTO]:
        calls.append((start, end))
        return list(await real(ext, start, end))

    adapter.inner.get_slots = spy  # type: ignore[method-assign]
    await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1 + timedelta(days=60), hospital_scope=None
    )
    assert calls == [(world.day1, world.day1 + timedelta(days=MAX_RANGE_DAYS - 1))]


async def test_unknown_time_of_day_is_a_validation_error(services: Services, world: World) -> None:
    with pytest.raises(ValidationFailed, match="morning, afternoon or evening"):
        await services.appointments.get_available_slots(
            world.sharma, world.day1, world.day1, hospital_scope=None, time_of_day="midnight"
        )


async def test_day_without_slots_returns_empty_result(services: Services, world: World) -> None:
    far = world.day1 + timedelta(days=10)  # the world only has 5 days of slots
    result = await services.appointments.get_available_slots(
        world.sharma, far, far, hospital_scope=None
    )
    assert result.slots == [] and result.more_available == 0


async def test_hospital_down_on_slot_search_is_hospital_unavailable(
    services: Services, world: World
) -> None:
    adapter = await wrap(services, world)
    adapter.on_get_slots = raise_adapter_error
    with pytest.raises(HospitalUnavailable):
        await services.appointments.get_available_slots(
            world.sharma, world.day1, world.day1, hospital_scope=None
        )


async def test_hospital_down_at_one_hospital_leaves_others_searchable(
    services: Services, world: World
) -> None:
    adapter = await wrap(services, world)
    adapter.on_get_slots = raise_adapter_error
    other = await services.appointments.get_available_slots(
        world.iyer, world.day1, world.day1, hospital_scope=None
    )
    assert len(other.slots) == 3


async def test_get_unscoped_unknown_id_is_not_found(services: Services, world: World) -> None:
    with pytest.raises(NotFound):
        await services.appointments.get_unscoped(uuid.uuid4())


async def test_get_for_actor_hides_another_patients_appointment(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9), patient=world.rahul)
    with pytest.raises(NotFound):
        await services.appointments.get_for_actor(appt.id, world.asha, hospital_scope=None)


async def test_slots_display_timezone_is_the_hospitals_and_start_is_utc(
    services: Services, world: World
) -> None:
    result = await services.appointments.get_available_slots(
        world.sharma, world.day1, world.day1, hospital_scope=None, time_of_day="morning"
    )
    first = result.slots[0]
    assert first.timezone == "Asia/Kolkata"
    assert first.start == world.at(0, 9) and first.start.utcoffset() == timedelta(0)


# --------------------------------------------------------------------------- book


async def test_stale_cache_without_the_slot_is_refreshed_once_at_booking(
    services: Services, world: World
) -> None:
    """The holder's slot is missing from a stale cache: the service asks the hospital again
    instead of failing."""
    start = world.at(0, 9)
    await SlotCache(services.redis).put(world.sharma, world.day1, [])
    appt = await services.appointments.book(
        action_id=new_id(),
        patient_id=world.asha,
        booked_by=world.asha,
        doctor_id=world.sharma,
        slot_start=start,
        lock_token="tok",
        hospital_scope=None,
    )
    assert appt.status == AppointmentStatus.CONFIRMED and appt.slot_start == start


async def test_slot_that_does_not_exist_at_the_hospital_is_unavailable(
    services: Services, world: World
) -> None:
    with pytest.raises(SlotUnavailable):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=world.at(0, 9, 15),  # not a slot boundary
            lock_token="tok",
            hospital_scope=None,
        )
    async with services.sessions() as s:
        assert await s.scalar(select(Appointment)) is None


async def test_slot_taken_at_hospital_cancels_held_row_and_is_unavailable(
    services: Services, world: World
) -> None:
    """A walk-in booked at the hospital desk between our slot read and our booking."""
    start = world.at(0, 9)
    hold = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    adapter = await services.adapters.get(world.hospital_id)
    await adapter.book(
        SlotDTO(doctor_external_id="D-SHARMA", start=start, end=start + timedelta(minutes=30)),
        PatientDTO(id=uuid.uuid4(), name="walk-in", phone=None, dob=None),
        idem_key="desk-1",
    )
    with pytest.raises(SlotUnavailable):
        await services.appointments.book(
            action_id=new_id(),
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=start,
            lock_token=hold.token,
            hospital_scope=None,
        )
    async with services.sessions() as s:
        rows = list(await s.scalars(select(Appointment)))
    assert [r.status for r in rows] == [AppointmentStatus.CANCELLED]
    assert "appointment.booked" not in await event_types(services)


async def test_replay_of_action_refused_by_hospital_stays_unavailable(
    services: Services, world: World
) -> None:
    adapter = await wrap(services, world)
    adapter.on_book = raise_adapter_rejected
    action = new_id()
    with pytest.raises(HospitalUnavailable):
        await book(services, world, world.at(0, 9), action=action)
    adapter.on_book = None
    with pytest.raises(SlotUnavailable):
        await services.appointments.book(
            action_id=action,
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=world.at(0, 9),
            lock_token="t",
            hospital_scope=None,
        )


async def test_book_stores_visit_reason(services: Services, world: World) -> None:
    appt = await book(services, world, world.at(0, 9), reason="follow-up")
    assert (await row(services, appt.id)).reason == "follow-up"


async def test_concurrent_replays_of_one_action_return_the_same_appointment(
    services: Services, world: World
) -> None:
    """Idempotency: the same action_id (e.g. a Confirm tap redelivered to two workers) racing
    itself must give one appointment and the same answer to both callers."""
    start = world.at(0, 9)
    hold = await services.appointments.hold(world.sharma, start, hospital_scope=None)
    action = new_id()

    async def attempt() -> AppointmentView:
        return await services.appointments.book(
            action_id=action,
            patient_id=world.asha,
            booked_by=world.asha,
            doctor_id=world.sharma,
            slot_start=start,
            lock_token=hold.token,
            hospital_scope=None,
        )

    a, b = await asyncio.gather(attempt(), attempt())
    assert a.id == b.id and a.status == b.status == AppointmentStatus.CONFIRMED
    async with services.sessions() as s:
        assert len(list(await s.scalars(select(Appointment)))) == 1
    assert (await event_types(services)).count("appointment.booked") == 1


async def test_ten_patients_racing_for_one_slot_yield_exactly_one_booking(
    services: Services, world: World
) -> None:
    start = world.at(1, 10)
    patients = [world.asha, world.rahul] * 5

    async def attempt(who: uuid.UUID) -> AppointmentView | Exception:
        try:
            # Every caller passes its own token, as if each had re-taken an expired hold.
            return await services.appointments.book(
                action_id=new_id(),
                patient_id=who,
                booked_by=who,
                doctor_id=world.sharma,
                slot_start=start,
                lock_token=uuid.uuid4().hex,
                hospital_scope=None,
            )
        except Exception as exc:
            return exc

    results = await asyncio.gather(*(attempt(p) for p in patients))
    ok = [r for r in results if isinstance(r, AppointmentView)]
    assert len(ok) == 1
    assert all(isinstance(r, SlotUnavailable) for r in results if r not in ok)


async def test_reconcile_of_held_row_retries_while_hospital_times_out(
    services: Services, world: World
) -> None:
    """A timeout keeps the row HELD and the reconcile job raises so the scheduler retries; a
    refusal abandons it; the scheduler's give-up hook frees it."""
    from app.errors import BookingPending

    adapter = await wrap(services, world)
    adapter.on_book = raise_adapter_error
    with pytest.raises(BookingPending):
        await book(services, world, world.at(0, 9))
    async with services.sessions() as s:
        appt_id = await s.scalar(select(Appointment.id))
    assert appt_id is not None
    assert (await row(services, appt_id)).status == AppointmentStatus.HELD
    with pytest.raises(BookingPending):
        await services.appointments.reconcile_held(appt_id)
    adapter.on_book = raise_adapter_rejected
    await services.appointments.reconcile_held(appt_id)  # refusal: abandoned, no raise
    assert (await row(services, appt_id)).status == AppointmentStatus.CANCELLED


# --------------------------------------------------------------------------- cancel


async def test_cancel_records_reason(services: Services, world: World) -> None:
    appt = await book(services, world, world.at(0, 9))
    await services.appointments.cancel(
        action_id=new_id(),
        appointment_id=appt.id,
        actor_id=world.asha,
        hospital_scope=None,
        reason="travelling",
    )
    assert (await row(services, appt.id)).reason == "travelling"


async def test_cancel_of_held_appointment_is_invalid_state(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9))
    await set_status(services, appt.id, AppointmentStatus.HELD)
    with pytest.raises(InvalidState):
        await services.appointments.cancel(
            action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
        )


async def test_repeated_cancel_is_idempotent_and_frees_slot_once(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9))
    for _ in range(2):
        out = await services.appointments.cancel(
            action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
        )
        assert out.status == AppointmentStatus.CANCELLED
    assert (await event_types(services)).count(SLOT_FREED) == 1


async def test_cancel_racing_a_status_change_during_hospital_call_emits_nothing(
    services: Services, world: World
) -> None:
    """The row leaves CONFIRMED while the hospital cancel is in flight (e.g. a hospital-side
    sync): the service reports the current status and emits no cancel/slot.freed."""
    appt = await book(services, world, world.at(0, 9))
    adapter = await wrap(services, world)

    async def changed_meanwhile() -> None:
        await set_status(services, appt.id, AppointmentStatus.COMPLETED)

    adapter.on_cancel = changed_meanwhile
    out = await services.appointments.cancel(
        action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
    )
    assert out.status == AppointmentStatus.COMPLETED
    assert SLOT_FREED not in await event_types(services)


async def test_concurrent_cancels_of_one_appointment_cancel_once(
    services: Services, world: World
) -> None:
    appt = await book(services, world, world.at(0, 9))

    async def attempt() -> AppointmentView | Exception:
        try:
            return await services.appointments.cancel(
                action_id=new_id(), appointment_id=appt.id, actor_id=world.asha, hospital_scope=None
            )
        except InvalidState as exc:
            return exc

    results = await asyncio.gather(attempt(), attempt(), attempt())
    assert any(isinstance(r, AppointmentView) for r in results)
    assert all(isinstance(r, AppointmentView | InvalidState) for r in results)
    assert (await row(services, appt.id)).status == AppointmentStatus.CANCELLED
    assert (await event_types(services)).count(SLOT_FREED) == 1


# --------------------------------------------------------------------------- reschedule


async def reschedule(
    services: Services,
    world: World,
    old: AppointmentView,
    start: datetime,
    token: str | None = None,
) -> AppointmentView:
    if token is None:
        token = (await services.appointments.hold(world.sharma, start, hospital_scope=None)).token
    return await services.appointments.reschedule(
        action_id=new_id(),
        appointment_id=old.id,
        actor_id=world.asha,
        new_doctor_id=world.sharma,
        new_slot_start=start,
        lock_token=token,
        hospital_scope=world.hospital_id,
    )


async def test_reschedule_to_the_same_slot_is_a_validation_error(
    services: Services, world: World
) -> None:
    old = await book(services, world, world.at(2, 9))
    with pytest.raises(ValidationFailed, match="same time"):
        await reschedule(services, world, old, world.at(2, 9), token="t")
    assert (await row(services, old.id)).status == AppointmentStatus.CONFIRMED


async def test_reschedule_books_new_slot_before_cancelling_old(
    services: Services, world: World
) -> None:
    """Order check: when the hospital cancel of the old slot runs, the new appointment is
    already CONFIRMED."""
    old = await book(services, world, world.at(2, 9))
    adapter = await wrap(services, world)
    seen: list[list[AppointmentStatus]] = []

    async def observe() -> None:
        async with services.sessions() as s:
            rows = await s.scalars(select(Appointment).order_by(Appointment.created_at))
            seen.append([r.status for r in rows])

    adapter.on_cancel = observe
    new = await reschedule(services, world, old, world.at(0, 17))
    assert seen == [[AppointmentStatus.CONFIRMED, AppointmentStatus.CONFIRMED]]
    assert (await row(services, new.id)).status == AppointmentStatus.CONFIRMED


async def test_hospital_down_on_reschedule_booking_keeps_old_appointment(
    services: Services, world: World
) -> None:
    old = await book(services, world, world.at(2, 9))
    adapter = await wrap(services, world)
    adapter.on_book = raise_adapter_rejected
    with pytest.raises(HospitalUnavailable):
        await reschedule(services, world, old, world.at(0, 17))
    kept = await row(services, old.id)
    assert kept.status == AppointmentStatus.CONFIRMED and kept.rescheduled_to is None
    async with services.sessions() as s:
        jobs = list(await s.scalars(select(ScheduledJob.type)))
    assert "appointment.complete_reschedule" not in jobs


async def test_reschedule_when_old_left_confirmed_during_booking_returns_new_only(
    services: Services, world: World
) -> None:
    """The old row is cancelled outside the mutex while the new slot is being booked: the new
    appointment stands, the old is not linked and no retry job is queued."""
    old = await book(services, world, world.at(2, 9))
    adapter = await wrap(services, world)

    async def cancelled_meanwhile() -> None:
        await set_status(services, old.id, AppointmentStatus.CANCELLED)

    adapter.on_book = cancelled_meanwhile
    new = await reschedule(services, world, old, world.at(0, 17))
    assert (await row(services, new.id)).status == AppointmentStatus.CONFIRMED
    gone = await row(services, old.id)
    assert gone.status == AppointmentStatus.CANCELLED and gone.rescheduled_to is None
    async with services.sessions() as s:
        jobs = list(await s.scalars(select(ScheduledJob.type)))
    assert "appointment.complete_reschedule" not in jobs


async def test_mark_rescheduled_leaves_a_row_that_changed_during_hospital_cancel(
    services: Services, world: World
) -> None:
    old = await book(services, world, world.at(2, 9))
    adapter = await wrap(services, world)

    async def changed_meanwhile() -> None:
        await set_status(services, old.id, AppointmentStatus.NO_SHOW)

    adapter.on_cancel = changed_meanwhile
    await reschedule(services, world, old, world.at(0, 17))
    assert (await row(services, old.id)).status == AppointmentStatus.NO_SHOW
    assert APPOINTMENT_RESCHEDULED not in await event_types(services)


async def test_reschedule_racing_cancel_of_same_appointment_has_one_consistent_outcome(
    services: Services, world: World
) -> None:
    """Cancel and reschedule of one appointment at once: one wins; the patient ends with
    either (old cancelled, no new) or (old rescheduled, new confirmed), slot.freed once."""
    old = await book(services, world, world.at(2, 9))
    hold = await services.appointments.hold(world.sharma, world.at(0, 17), hospital_scope=None)

    async def do_cancel() -> AppointmentView | Exception:
        try:
            return await services.appointments.cancel(
                action_id=new_id(), appointment_id=old.id, actor_id=world.asha, hospital_scope=None
            )
        except InvalidState as exc:
            return exc

    async def do_reschedule() -> AppointmentView | Exception:
        try:
            return await reschedule(services, world, old, world.at(0, 17), token=hold.token)
        except InvalidState as exc:
            return exc

    c, r = await asyncio.gather(do_cancel(), do_reschedule())
    assert isinstance(c, InvalidState) != isinstance(r, InvalidState)  # exactly one refused
    final_old = await row(services, old.id)
    async with services.sessions() as s:
        confirmed = list(
            await s.scalars(
                select(Appointment).where(Appointment.status == AppointmentStatus.CONFIRMED)
            )
        )
    if isinstance(r, AppointmentView):
        assert final_old.status == AppointmentStatus.RESCHEDULED
        assert [a.id for a in confirmed] == [r.id]
    else:
        assert final_old.status == AppointmentStatus.CANCELLED and confirmed == []
    assert (await event_types(services)).count(SLOT_FREED) == 1


async def test_complete_reschedule_for_unknown_appointment_is_a_no_op(
    services: Services, world: World
) -> None:
    await services.appointments.complete_reschedule(uuid.uuid4(), new_id())
    assert await event_types(services) == []
