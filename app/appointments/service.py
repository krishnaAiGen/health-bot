"""Appointment service: the single writer of `appointments` (PRD 7.1).

Zero double bookings rests on three layers: a Redis hold per slot while the patient decides,
a HELD row under the `uq_active_slot` partial unique index once they confirm, and the hospital
system's own booking.

Booking writes intent before calling the hospital: HELD row -> adapter.book (idempotent on
action_id) -> CONFIRMED. A crash between the hospital call and the commit leaves a HELD row that
a replay of the same action, or the `appointment.reconcile_held` job, finishes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import structlog
from redis.asyncio import Redis
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments import repository as repo
from app.appointments.locks import Mutex, SlotLocks
from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.ranking import Profile, score_slot
from app.db import new_id, utcnow
from app.errors import (
    BookingPending,
    HospitalUnavailable,
    InvalidState,
    NotFound,
    PermissionDenied,
    SlotUnavailable,
    ValidationFailed,
)
from app.events.envelope import (
    APPOINTMENT_BOOKED,
    APPOINTMENT_CANCELLED,
    APPOINTMENT_EVENTS,
    APPOINTMENT_RESCHEDULED,
    SLOT_FREED,
)
from app.events.outbox import add_event
from app.hospitals.service import Directory, DoctorView
from app.integrations.base import (
    AdapterError,
    AdapterRejected,
    PatientDTO,
    SlotDTO,
    SlotTakenAtHospital,
)
from app.integrations.circuit import CircuitOpen
from app.integrations.registry import AdapterRegistry
from app.integrations.slot_cache import SlotCache
from app.patients.service import PatientService
from app.scheduler.models import JobStatus, ScheduledJob

log = structlog.get_logger(__name__)

MAX_RANGE_DAYS = 14
MIN_LEAD = timedelta(minutes=15)  # don't offer or book a slot starting in the next 15 minutes
RESCHEDULE_RETRY_JOB = "appointment.complete_reschedule"
RECONCILE_HELD_JOB = "appointment.reconcile_held"
RECONCILE_AFTER = timedelta(minutes=5)

TIME_OF_DAY: dict[str, tuple[time, time]] = {
    "morning": (time(5, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(17, 0)),
    "evening": (time(17, 0), time(23, 59, 59)),
}


# --------------------------------------------------------------------------- slot ids


def encode_slot_id(doctor_id: uuid.UUID, start: datetime) -> str:
    """Opaque id the LLM passes back: doctor + start epoch. Re-validated on every use."""
    return f"{doctor_id.hex}-{int(start.timestamp())}"


def decode_slot_id(slot_id: str) -> tuple[uuid.UUID, datetime]:
    try:
        hex_part, epoch = slot_id.strip().rsplit("-", 1)
        return uuid.UUID(hex=hex_part), datetime.fromtimestamp(int(epoch), tz=UTC)
    except (ValueError, AttributeError, OverflowError, OSError) as exc:
        msg = "That slot id is not valid; please pick from the offered slots."
        raise ValidationFailed(msg) from exc


@dataclass(frozen=True)
class AvailableSlot:
    slot_id: str
    doctor_id: uuid.UUID
    doctor_name: str
    hospital_id: uuid.UUID
    hospital_name: str
    specialty: str | None
    branch: str | None
    doctor_gender: str | None
    doctor_languages: tuple[str, ...]
    timezone: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class SlotSearch:
    slots: list[AvailableSlot]
    more_available: int


@dataclass(frozen=True)
class VisitView:
    appointment_id: uuid.UUID
    doctor_id: uuid.UUID
    doctor_name: str
    specialty: str | None
    branch: str | None
    hospital_id: uuid.UUID
    start: datetime
    timezone: str


@dataclass(frozen=True)
class Hold:
    doctor_id: uuid.UUID
    start: datetime
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class AppointmentView:
    id: uuid.UUID
    patient_id: uuid.UUID
    booked_by: uuid.UUID
    doctor_id: uuid.UUID
    doctor_name: str
    specialty: str | None
    branch: str | None
    hospital_id: uuid.UUID
    hospital_name: str
    timezone: str
    slot_start: datetime
    slot_end: datetime
    status: AppointmentStatus
    rescheduled_to: uuid.UUID | None
    person_label: str = "you"
    old_cancel_pending: bool = False


def _view(a: Appointment, d: DoctorView) -> AppointmentView:
    return AppointmentView(
        id=a.id,
        patient_id=a.patient_id,
        booked_by=a.booked_by,
        doctor_id=a.doctor_id,
        doctor_name=d.name,
        specialty=d.specialty,
        branch=d.branch,
        hospital_id=a.hospital_id,
        hospital_name=d.hospital_name,
        timezone=d.timezone,
        slot_start=a.slot_start,
        slot_end=a.slot_end,
        status=a.status,
        rescheduled_to=a.rescheduled_to,
    )


def _event_payload(a: Appointment, **extra: object) -> dict[str, object]:
    return {
        "appointment_id": str(a.id),
        "patient_id": str(a.patient_id),
        "booked_by": str(a.booked_by),
        "doctor_id": str(a.doctor_id),
        "hospital_id": str(a.hospital_id),
        "slot_start": a.slot_start.astimezone(UTC).isoformat(),
        "slot_end": a.slot_end.astimezone(UTC).isoformat(),
        "status": a.status.value,
        **extra,
    }


def _definitely_not_booked(exc: BaseException) -> bool:
    """True when the hospital cannot have accepted the booking: it refused it, the circuit was
    open, or the connection was never made. A timeout or 5xx after the request went out is
    ambiguous: the booking may exist, so it is reconciled instead of abandoned."""
    import httpx

    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, AdapterRejected | CircuitOpen | httpx.ConnectError):
            return True
        if isinstance(seen, ConnectionRefusedError):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _is_circuit_open(exc: BaseException) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, CircuitOpen):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _require_aware(start: datetime) -> None:
    if start.tzinfo is None:
        raise ValidationFailed("Slot times must include a timezone.")


class AppointmentService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        adapters: AdapterRegistry,
        *,
        directory: Directory | None = None,
        patients: PatientService | None = None,
        cache: SlotCache | None = None,
        hold_ttl_s: int = 120,
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._locks = SlotLocks(redis)
        self._adapters = adapters
        self._cache = cache or SlotCache(redis)
        self._directory = directory or Directory(sessions)
        self._patients = patients or PatientService(sessions)
        self.hold_ttl_s = hold_ttl_s

    # ------------------------------------------------------------------ reads

    async def _hospital_slots(
        self, doctor: DoctorView, date_from: date, date_to: date
    ) -> list[SlotDTO]:
        """Free slots per the hospital for local days [from, to]: cache per day, and one
        adapter call covering every missing day."""
        days = [date_from + timedelta(days=i) for i in range((date_to - date_from).days + 1)]
        by_day: dict[date, list[SlotDTO] | None] = {
            d: await self._cache.get(doctor.id, d) for d in days
        }
        missing = [d for d, v in by_day.items() if v is None]
        if missing:
            adapter = await self._adapters.get(doctor.hospital_id)
            try:
                fetched = await adapter.get_slots(doctor.external_id, min(missing), max(missing))
            except AdapterError as exc:
                raise HospitalUnavailable() from exc
            tz = ZoneInfo(doctor.timezone)
            grouped: dict[date, list[SlotDTO]] = {d: [] for d in missing}
            for s in fetched:
                local_day = s.start.astimezone(tz).date()
                if local_day in grouped:
                    grouped[local_day].append(s)
            for d, slots in grouped.items():
                await self._cache.put(doctor.id, d, slots)
                by_day[d] = slots
        return [s for d in days for s in by_day[d] or []]

    async def _free_slots(
        self, doctor: DoctorView, date_from: date, date_to: date, now: datetime
    ) -> list[AvailableSlot]:
        tz = ZoneInfo(doctor.timezone)
        raw = [
            s
            for s in await self._hospital_slots(doctor, date_from, date_to)
            if s.start >= now + MIN_LEAD
        ]
        if not raw:
            return []
        lo = datetime.combine(date_from, time.min, tzinfo=tz)
        hi = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz)
        async with self._sessions() as s:
            booked = await repo.active_starts(s, doctor.id, lo, hi)
        held = await self._locks.held_starts(doctor.id, [x.start for x in raw])
        return [
            AvailableSlot(
                slot_id=encode_slot_id(doctor.id, x.start),
                doctor_id=doctor.id,
                doctor_name=doctor.name,
                hospital_id=doctor.hospital_id,
                hospital_name=doctor.hospital_name,
                specialty=doctor.specialty,
                branch=x.branch or doctor.branch,
                doctor_gender=doctor.gender,
                doctor_languages=doctor.languages,
                timezone=doctor.timezone,
                start=x.start,
                end=x.end,
            )
            for x in raw
            if x.start not in booked and x.start not in held
        ]

    async def get_available_slots(
        self,
        doctor_id: uuid.UUID,
        date_from: date,
        date_to: date,
        *,
        hospital_scope: uuid.UUID | None,
        time_of_day: str | None = None,
        profile: Profile | None = None,
        limit: int = 3,
        now: datetime | None = None,
    ) -> SlotSearch:
        now = now or utcnow()
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        if (date_to - date_from).days >= MAX_RANGE_DAYS:
            date_to = date_from + timedelta(days=MAX_RANGE_DAYS - 1)
        doctor = await self._directory.get_doctor(doctor_id, hospital_scope=hospital_scope)
        free = await self._free_slots(doctor, date_from, date_to, now)
        if time_of_day:
            window = TIME_OF_DAY.get(time_of_day.strip().lower())
            if window is None:
                raise ValidationFailed("time_of_day must be morning, afternoon or evening.")
            tz = ZoneInfo(doctor.timezone)
            free = [s for s in free if window[0] <= s.start.astimezone(tz).time() < window[1]]
        p = profile or Profile.empty()
        ranked = sorted(free, key=lambda s: (-score_slot(s, p, now), s.start))
        return SlotSearch(slots=ranked[:limit], more_available=max(0, len(ranked) - limit))

    async def find_slot(
        self, doctor_id: uuid.UUID, start: datetime, *, hospital_scope: uuid.UUID | None
    ) -> AvailableSlot:
        """The slot if it is bookable right now, else SlotUnavailable."""
        _require_aware(start)
        doctor = await self._directory.get_doctor(doctor_id, hospital_scope=hospital_scope)
        local_day = start.astimezone(ZoneInfo(doctor.timezone)).date()
        for s in await self._free_slots(doctor, local_day, local_day, utcnow()):
            if s.start == start:
                return s
        raise SlotUnavailable()

    async def alternatives(
        self,
        doctor_id: uuid.UUID,
        around: datetime,
        *,
        hospital_scope: uuid.UUID | None,
        profile: Profile | None = None,
        n: int = 3,
    ) -> list[AvailableSlot]:
        doctor = await self._directory.get_doctor(doctor_id, hospital_scope=hospital_scope)
        tz = ZoneInfo(doctor.timezone)
        first = max(around.astimezone(tz).date(), utcnow().astimezone(tz).date())
        result = await self.get_available_slots(
            doctor_id,
            first,
            first + timedelta(days=3),
            hospital_scope=hospital_scope,
            profile=profile,
            limit=n,
        )
        return result.slots

    async def get_unscoped(self, appointment_id: uuid.UUID) -> AppointmentView:
        """No authorization: for workers and tests only. Tools must use get_for_actor."""
        async with self._sessions() as s:
            a = await repo.get(s, appointment_id)
        if a is None:
            raise NotFound("I couldn't find that appointment.")
        return _view(a, await self._directory.get_doctor(a.doctor_id, include_inactive=True))

    async def get_for_actor(
        self,
        appointment_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        hospital_scope: uuid.UUID | None,
    ) -> AppointmentView:
        """The appointment if the actor may manage it (self or a dependant) and it belongs to
        the channel's hospital. Anything else looks like 'not found'."""
        try:
            view = await self.get_unscoped(appointment_id)
            await self._authorize(actor_id, view.patient_id)
        except PermissionDenied as exc:
            raise NotFound("I couldn't find that appointment.") from exc
        if hospital_scope is not None and view.hospital_id != hospital_scope:
            raise NotFound("I couldn't find that appointment.")
        return view

    async def list_upcoming(
        self,
        actor_id: uuid.UUID,
        *,
        include_family: bool = True,
        hospital_scope: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> list[AppointmentView]:
        now = now or utcnow()
        labels: dict[uuid.UUID, str] = {actor_id: "you"}
        if include_family:
            for dep in await self._patients.list_dependants(actor_id):
                name = dep.patient.name or "family member"
                labels[dep.patient.id] = f"{name} ({dep.relation})" if dep.relation else name
        async with self._sessions() as s:
            rows = await repo.upcoming_with_details(s, list(labels), now)
        out = []
        for a, d, h in rows:
            if hospital_scope is not None and a.hospital_id != hospital_scope:
                continue
            dv = DoctorView(
                id=d.id,
                hospital_id=h.id,
                hospital_name=h.name,
                timezone=h.timezone,
                external_id=d.external_id,
                name=d.name or d.external_id,
                specialty=d.specialty,
                branch=d.branch,
                gender=d.gender,
                languages=tuple(d.languages or ()),
            )
            out.append(replace(_view(a, dv), person_label=labels[a.patient_id]))
        return out

    async def booking_history(
        self, patient_id: uuid.UUID, *, as_of: uuid.UUID | None = None, limit: int = 10
    ) -> list[VisitView]:
        """Read model for memory inference: last bookings, optionally as of one booking."""
        async with self._sessions() as s:
            trigger = await repo.get(s, as_of) if as_of else None
            if as_of is not None and trigger is None:
                return []
            rows = await repo.history(s, patient_id, limit=limit, as_of=trigger)
        return [
            VisitView(
                appointment_id=a.id,
                doctor_id=a.doctor_id,
                doctor_name=d.name or "",
                specialty=d.specialty,
                branch=d.branch,
                hospital_id=a.hospital_id,
                start=a.slot_start,
                timezone=h.timezone,
            )
            for a, d, h in rows
        ]

    # ------------------------------------------------------------------ holds

    async def hold(
        self,
        doctor_id: uuid.UUID,
        start: datetime,
        *,
        hospital_scope: uuid.UUID | None,
        ttl_s: int | None = None,
    ) -> Hold:
        await self.find_slot(doctor_id, start, hospital_scope=hospital_scope)
        ttl = ttl_s or self.hold_ttl_s
        token = await self._locks.hold(doctor_id, start, ttl)
        return Hold(doctor_id, start, token, utcnow() + timedelta(seconds=ttl))

    async def release(self, doctor_id: uuid.UUID, start: datetime, token: str) -> bool:
        return await self._locks.release(doctor_id, start, token)

    # ------------------------------------------------------------------ writes

    async def _authorize(self, actor_id: uuid.UUID, patient_id: uuid.UUID) -> None:
        """Self, or a live guardian relation. `booked_by` alone grants nothing, so a removed
        guardian loses access."""
        if not await self._patients.can_act_for(actor_id, patient_id):
            raise PermissionDenied()

    @asynccontextmanager
    async def _appointment_lock(self, appointment_id: uuid.UUID) -> AsyncIterator[None]:
        """Serialize cancel / reschedule / retry jobs on one appointment."""
        mutex = Mutex(self._redis, f"lock:appt:{appointment_id}")
        if not await mutex.acquire():
            raise InvalidState("That appointment is being changed right now. Please try again.")
        try:
            yield
        finally:
            await mutex.release()

    async def book(
        self,
        *,
        action_id: uuid.UUID,
        patient_id: uuid.UUID,
        booked_by: uuid.UUID,
        doctor_id: uuid.UUID,
        slot_start: datetime,
        lock_token: str,
        hospital_scope: uuid.UUID | None,
        reason: str | None = None,
        lock_ttl_s: int | None = None,
    ) -> AppointmentView:
        _require_aware(slot_start)
        if not await self._patients.can_act_for(booked_by, patient_id):
            raise PermissionDenied("You can only book for yourself or your family members.")

        async with self._sessions() as s:
            existing = await repo.get_by_action(s, action_id)
        if existing is not None:
            return await self._replay(existing, patient_id, booked_by)

        doctor = await self._directory.get_doctor(doctor_id, hospital_scope=hospital_scope)
        if slot_start < utcnow() + MIN_LEAD:
            raise SlotUnavailable("That time is too soon or has already passed.")
        if not await self._locks.ensure(
            doctor_id, slot_start, lock_token, lock_ttl_s or self.hold_ttl_s
        ):
            raise SlotUnavailable()
        try:
            slot = await self._slot_for_holder(doctor, slot_start)
            appt_id = await self._insert_held(
                action_id=action_id,
                patient_id=patient_id,
                booked_by=booked_by,
                doctor=doctor,
                slot=slot,
                reason=reason,
            )
        finally:
            # The HELD row now guards the slot via uq_active_slot.
            await self._locks.release(doctor_id, slot_start, lock_token)
        if appt_id is None:  # a concurrent replay of the same action inserted first
            async with self._sessions() as s:
                existing = await repo.get_by_action(s, action_id)
            assert existing is not None
            return await self._replay(existing, patient_id, booked_by)
        return await self._finish_held(appt_id, first_attempt=True)

    async def _replay(
        self, existing: Appointment, patient_id: uuid.UUID, booked_by: uuid.UUID
    ) -> AppointmentView:
        if existing.patient_id != patient_id or existing.booked_by != booked_by:
            raise PermissionDenied()
        if existing.status == AppointmentStatus.HELD:
            return await self._finish_held(existing.id)
        if existing.status in (AppointmentStatus.CANCELLED,) and existing.external_ref is None:
            raise SlotUnavailable()  # the first attempt was refused by the hospital
        doctor = await self._directory.get_doctor(existing.doctor_id, include_inactive=True)
        return _view(existing, doctor)

    async def _slot_for_holder(self, doctor: DoctorView, start: datetime) -> SlotDTO:
        """The hospital's slot (the caller holds the Redis lock, so it is not 'held' to us)."""
        local_day = start.astimezone(ZoneInfo(doctor.timezone)).date()
        for attempt in range(2):
            for s in await self._hospital_slots(doctor, local_day, local_day):
                if s.start == start:
                    return s
            if attempt == 0:  # cache may be stale; ask the hospital directly once
                await self._cache.invalidate(doctor.id, local_day)
        raise SlotUnavailable()

    async def _insert_held(
        self,
        *,
        action_id: uuid.UUID,
        patient_id: uuid.UUID,
        booked_by: uuid.UUID,
        doctor: DoctorView,
        slot: SlotDTO,
        reason: str | None,
    ) -> uuid.UUID | None:
        """Insert the HELD row plus its reconcile job. None if this action already has a row;
        SlotUnavailable if another active row owns the slot."""
        async with self._sessions() as s:
            appt = Appointment(
                id=new_id(),
                patient_id=patient_id,
                booked_by=booked_by,
                doctor_id=doctor.id,
                hospital_id=doctor.hospital_id,
                slot_start=slot.start,
                slot_end=slot.end,
                status=AppointmentStatus.HELD,
                reason=reason,
                action_id=action_id,
            )
            s.add(appt)
            s.add(
                ScheduledJob(
                    id=new_id(),
                    type=RECONCILE_HELD_JOB,
                    payload={"appointment_id": str(appt.id)},
                    run_at=utcnow() + RECONCILE_AFTER,
                    dedupe_key=f"reconcile:{appt.id}",
                )
            )
            try:
                await s.commit()
            except IntegrityError as exc:
                await s.rollback()
                if "uq_active_slot" in str(exc.orig):
                    raise SlotUnavailable() from exc
                return None  # action_id unique violation
            return appt.id

    async def _finish_held(
        self, appointment_id: uuid.UUID, *, first_attempt: bool = False
    ) -> AppointmentView:
        """HELD -> hospital booking (idempotent on action_id) -> CONFIRMED + appointment.booked."""
        async with self._sessions() as s:
            row = await repo.get(s, appointment_id)
        assert row is not None and row.action_id is not None
        doctor = await self._directory.get_doctor(row.doctor_id, include_inactive=True)
        if row.status != AppointmentStatus.HELD:
            return _view(row, doctor)
        patient = await self._patients.get(row.patient_id)
        adapter = await self._adapters.get(row.hospital_id)
        try:
            external_ref = await adapter.book(
                SlotDTO(
                    doctor_external_id=doctor.external_id,
                    start=row.slot_start,
                    end=row.slot_end,
                    branch=doctor.branch,
                ),
                PatientDTO(id=patient.id, name=patient.name, phone=patient.phone, dob=patient.dob),
                idem_key=str(row.action_id),
            )
        except SlotTakenAtHospital as exc:
            await self._abandon_held(row.id)
            raise SlotUnavailable() from exc
        except AdapterError as exc:
            # An open circuit only proves "not booked" on the first attempt; on a replay or
            # reconcile an earlier, timed-out attempt may have booked it, so retry later.
            if _definitely_not_booked(exc) and (first_attempt or not _is_circuit_open(exc)):
                # Refused (4xx), never sent (circuit open) or never connected: not booked.
                await self._abandon_held(row.id)
                raise HospitalUnavailable() from exc
            # Timeout / 5xx after retries: the hospital may have booked it. Keep the HELD row
            # (it still guards the slot); the reconcile job replays the same idempotency key.
            await self._reschedule_reconcile(row.id)
            raise BookingPending() from exc

        async with self._sessions() as s:
            locked = await repo.get(s, appointment_id, lock=True)
            assert locked is not None
            if locked.status == AppointmentStatus.HELD:
                locked.status = AppointmentStatus.CONFIRMED
                locked.external_ref = external_ref
                add_event(
                    s,
                    topic=APPOINTMENT_EVENTS,
                    key=str(locked.doctor_id),
                    type=APPOINTMENT_BOOKED,
                    payload=_event_payload(locked),
                    hospital_id=locked.hospital_id,
                )
            await s.commit()
        await self._cache.invalidate(
            locked.doctor_id, locked.slot_start.astimezone(ZoneInfo(doctor.timezone)).date()
        )
        log.info("appointment_booked", appointment_id=str(locked.id))
        return _view(locked, doctor)

    async def _abandon_held(self, appointment_id: uuid.UUID) -> None:
        async with self._sessions() as s:
            row = await repo.get(s, appointment_id, lock=True)
            if row is not None and row.status == AppointmentStatus.HELD:
                row.status = AppointmentStatus.CANCELLED
            await s.commit()

    async def reconcile_held(self, appointment_id: uuid.UUID) -> None:
        """Scheduler job: finish a booking still HELD (process died after the insert, or the
        hospital timed out). Raises BookingPending while the hospital is still unreachable so
        the scheduler retries; `abandon_unreconciled` runs when it gives up."""
        try:
            await self._finish_held(appointment_id)
        except (SlotUnavailable, HospitalUnavailable):
            log.warning("reconcile_held_abandoned", appointment_id=str(appointment_id))

    async def abandon_unreconciled(self, appointment_id: uuid.UUID) -> None:
        """Scheduler gave up on a HELD row: free our slot. The hospital side, if it booked,
        needs a human; the caller opens a ticket."""
        await self._abandon_held(appointment_id)

    async def _reschedule_reconcile(self, appointment_id: uuid.UUID) -> None:
        async with self._sessions() as s:
            await s.execute(
                update(ScheduledJob)
                .where(
                    ScheduledJob.dedupe_key == f"reconcile:{appointment_id}",
                    ScheduledJob.status == JobStatus.PENDING,
                )
                .values(run_at=utcnow() + timedelta(minutes=1))
            )
            await s.commit()

    async def cancel(
        self,
        *,
        action_id: uuid.UUID,
        appointment_id: uuid.UUID,
        actor_id: uuid.UUID,
        hospital_scope: uuid.UUID | None,
        reason: str | None = None,
    ) -> AppointmentView:
        async with self._appointment_lock(appointment_id):
            view = await self.get_for_actor(appointment_id, actor_id, hospital_scope=hospital_scope)
            if view.status == AppointmentStatus.CANCELLED:
                return view  # idempotent
            if view.status != AppointmentStatus.CONFIRMED:
                raise InvalidState("That appointment can no longer be cancelled.")
            async with self._sessions() as s:
                appt = await repo.get(s, appointment_id)
            assert appt is not None
            adapter = await self._adapters.get(appt.hospital_id)
            try:
                if appt.external_ref:
                    await adapter.cancel(appt.external_ref, idem_key=str(action_id))
            except AdapterError as exc:
                raise HospitalUnavailable() from exc

            async with self._sessions() as s:
                row = await repo.get(s, appointment_id, lock=True)
                assert row is not None
                if row.status != AppointmentStatus.CONFIRMED:
                    current = row.status  # read before rollback expires the row
                    await s.rollback()
                    return replace(view, status=current)
                row.status = AppointmentStatus.CANCELLED
                if reason:
                    row.reason = reason
                add_event(
                    s,
                    topic=APPOINTMENT_EVENTS,
                    key=str(row.doctor_id),
                    type=APPOINTMENT_CANCELLED,
                    payload=_event_payload(row, cancel_action_id=str(action_id)),
                    hospital_id=row.hospital_id,
                )
                add_event(
                    s,
                    topic=APPOINTMENT_EVENTS,
                    key=str(row.doctor_id),
                    type=SLOT_FREED,
                    payload=_event_payload(row),
                    hospital_id=row.hospital_id,
                )
                await s.commit()
        await self._cache.invalidate(
            row.doctor_id, row.slot_start.astimezone(ZoneInfo(view.timezone)).date()
        )
        return replace(view, status=AppointmentStatus.CANCELLED)

    async def reschedule(
        self,
        *,
        action_id: uuid.UUID,
        appointment_id: uuid.UUID,
        actor_id: uuid.UUID,
        new_doctor_id: uuid.UUID,
        new_slot_start: datetime,
        lock_token: str,
        hospital_scope: uuid.UUID | None,
        lock_ttl_s: int | None = None,
    ) -> AppointmentView:
        """Book the new slot first, then cancel the old one (FR-6: never leave the patient with
        no appointment). The link old -> new and a retry job are committed before the hospital
        cancel, so a failure or crash there is finished later by `complete_reschedule`."""
        async with self._appointment_lock(appointment_id):
            old = await self.get_for_actor(appointment_id, actor_id, hospital_scope=hospital_scope)
            if old.rescheduled_to is not None:  # idempotent replay
                new = await self.get_unscoped(old.rescheduled_to)
                return replace(new, old_cancel_pending=old.status == AppointmentStatus.CONFIRMED)
            if old.status != AppointmentStatus.CONFIRMED:
                raise InvalidState("That appointment can no longer be rescheduled.")
            if new_doctor_id == old.doctor_id and new_slot_start == old.slot_start:
                raise ValidationFailed("That's the same time as the current appointment.")

            new = await self.book(
                action_id=action_id,
                patient_id=old.patient_id,
                booked_by=actor_id,
                doctor_id=new_doctor_id,
                slot_start=new_slot_start,
                lock_token=lock_token,
                hospital_scope=hospital_scope,
                lock_ttl_s=lock_ttl_s,
            )
            async with self._sessions() as s:
                row = await repo.get(s, old.id, lock=True)
                assert row is not None
                if row.status != AppointmentStatus.CONFIRMED:  # cancelled meanwhile
                    await s.rollback()
                    return new
                row.rescheduled_to = new.id
                s.add(
                    ScheduledJob(
                        id=new_id(),
                        type=RESCHEDULE_RETRY_JOB,
                        payload={"old_id": str(old.id), "action_id": str(action_id)},
                        run_at=utcnow() + timedelta(minutes=1),
                        dedupe_key=f"reschedule:{old.id}",
                    )
                )
                await s.commit()
            try:
                await self._cancel_old_at_hospital(old.id, action_id)
            except HospitalUnavailable:
                log.warning("reschedule_old_cancel_deferred", appointment_id=str(old.id))
                return replace(new, old_cancel_pending=True)
            await self._mark_rescheduled(old.id, new.id)
            return new

    async def _cancel_old_at_hospital(self, old_id: uuid.UUID, action_id: uuid.UUID) -> None:
        async with self._sessions() as s:
            old = await repo.get(s, old_id)
        assert old is not None
        adapter = await self._adapters.get(old.hospital_id)
        try:
            if old.external_ref:
                await adapter.cancel(old.external_ref, idem_key=f"{action_id}:cancel-old")
        except AdapterError as exc:
            raise HospitalUnavailable() from exc

    async def _mark_rescheduled(self, old_id: uuid.UUID, new_appt_id: uuid.UUID) -> None:
        """CONFIRMED (linked to new) -> RESCHEDULED. Any other state is left alone, so a
        cancel that won the race is never overwritten and slot.freed is emitted once."""
        async with self._sessions() as s:
            row = await repo.get(s, old_id, lock=True)
            assert row is not None
            if row.status != AppointmentStatus.CONFIRMED or row.rescheduled_to != new_appt_id:
                await s.rollback()
                return
            row.status = AppointmentStatus.RESCHEDULED
            add_event(
                s,
                topic=APPOINTMENT_EVENTS,
                key=str(row.doctor_id),
                type=APPOINTMENT_RESCHEDULED,
                payload=_event_payload(row, new_appointment_id=str(new_appt_id)),
                hospital_id=row.hospital_id,
            )
            add_event(
                s,
                topic=APPOINTMENT_EVENTS,
                key=str(row.doctor_id),
                type=SLOT_FREED,
                payload=_event_payload(row),
                hospital_id=row.hospital_id,
            )
            await s.commit()
        doctor = await self._directory.get_doctor(row.doctor_id, include_inactive=True)
        await self._cache.invalidate(
            row.doctor_id, row.slot_start.astimezone(ZoneInfo(doctor.timezone)).date()
        )

    async def complete_reschedule(self, old_id: uuid.UUID, action_id: uuid.UUID) -> None:
        """Scheduler job for a deferred old-slot cancel. Raises to be retried.

        If the new appointment was cancelled in the meantime, the old one is kept (the link is
        cleared) so the patient is never left with nothing."""
        async with self._appointment_lock(old_id):
            async with self._sessions() as s:
                old = await repo.get(s, old_id)
            if old is None or old.status != AppointmentStatus.CONFIRMED or not old.rescheduled_to:
                return
            new = await self.get_unscoped(old.rescheduled_to)
            if new.status != AppointmentStatus.CONFIRMED:
                async with self._sessions() as s:
                    row = await repo.get(s, old_id, lock=True)
                    assert row is not None
                    row.rescheduled_to = None
                    await s.commit()
                return
            await self._cancel_old_at_hospital(old_id, action_id)
            await self._mark_rescheduled(old_id, new.id)
