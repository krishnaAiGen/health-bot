"""Waitlist service (PRD 7.2, FR-9, FR-10).

- Join: a `waitlist_entries` row for the patient's current appointment (doctor, earliest date,
  time window) plus `ZADD waitlist:{doctor_id} {joined_at} {entry_id}`.
- On `slot.freed`: the first ACTIVE entry for that doctor whose window allows the slot, whose
  current appointment is later, and whose profile does not avoid the doctor, gets the slot held
  for `OFFER_HOLD_TTL_S` (600 s), a PENDING `waitlist_offers` row, the `waitlist_offer` template
  with Accept / Decline buttons and an `offer.expire` job at `expires_at`.
- Accept (button, no LLM): reschedule the current appointment onto the offered slot with the
  offer's lock token (`action_id` = offer id, so a replay is idempotent) → entry FULFILLED. The
  old slot's own `slot.freed` then chains to the next candidate.
- Decline / expiry: offer DECLINED / EXPIRED, hold released, next candidate offered; nobody left
  → the slot's cache day is invalidated so it is back in the general pool.
- One PENDING offer per slot at a time (DB partial unique index + a per-slot Redis mutex).

Offer state changes take a per-offer Redis mutex, so a double tap, a tap racing the expiry job,
or two deliveries of the same tap are serialized; each path re-reads the offer and acts only on
PENDING. Offer expiry is checked against `expires_at` here, never inferred from the Redis hold
(an expired hold may be re-taken, docs/decisions.md)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.locks import Mutex
from app.appointments.models import AppointmentStatus
from app.appointments.service import (
    MIN_LEAD,
    TIME_OF_DAY,
    AppointmentService,
    AppointmentView,
)
from app.db import new_id, utcnow
from app.errors import (
    HospitalUnavailable,
    InvalidState,
    NotFound,
    PermissionDenied,
    SlotUnavailable,
    ValidationFailed,
)
from app.events.envelope import WAITLIST_EVENTS
from app.events.outbox import add_event
from app.hospitals.service import Directory, DoctorView
from app.integrations.slot_cache import SlotCache
from app.notifications import templates
from app.notifications.service import channel_for
from app.patients.service import PatientService, PatientView
from app.scheduler.jobs import schedule_job
from app.waitlist.models import (
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
    WaitlistOfferStatus,
)

if TYPE_CHECKING:
    from app.agent.deps import AgentDeps
    from app.channel.whatsapp_client import WhatsAppClient
    from app.memory.service import MemoryService

log = structlog.get_logger(__name__)

OFFER_EXPIRE_JOB = "offer.expire"

# waitlist-events types (PRD 8.3); keyed by patient_id.
WAITLIST_JOINED = "waitlist.joined"
WAITLIST_LEFT = "waitlist.left"
OFFER_CREATED = "offer.created"
OFFER_ACCEPTED = "offer.accepted"
OFFER_DECLINED = "offer.declined"
OFFER_EXPIRED = "offer.expired"

OFFER_GONE_REPLY = "That offer is no longer available."
OFFER_EXPIRED_REPLY = (
    "Sorry, that offer has expired and the slot was released. You're still on the waitlist."
)
DECLINED_REPLY = "No problem, you keep your current appointment and stay on the waitlist."
BUSY_REPLY = "We're still confirming that slot for you. Please wait a moment."
TAKEN_REPLY = "Sorry, that slot was just taken. You keep your current appointment."
APPOINTMENT_GONE_REPLY = (
    "Your current appointment can no longer be moved, so I couldn't use that slot."
)

_MUTEX_WAIT_S = 5.0


def zset_key(doctor_id: uuid.UUID) -> str:
    return f"waitlist:{doctor_id}"


def _fmt(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%a %-d %b, %-I:%M %p")


# --------------------------------------------------------------------------- time windows


def _parse_hhmm(text: str) -> time:
    text = text.strip()
    if text in ("24:00", "24:00:00"):
        return time.max
    hh, mm = text.split(":")[:2]
    return time(int(hh), int(mm))


def normalize_window(raw: Any) -> dict[str, str] | None:
    """'morning' | 'afternoon' | 'evening' | 'HH:MM-HH:MM' | {start, end} -> {start, end[, label]}
    in the hospital's local time. None = any time of day."""
    if raw is None or raw == "" or raw == {}:
        return None
    try:
        if isinstance(raw, dict):
            start, end, label = str(raw["start"]), str(raw["end"]), raw.get("label")
        else:
            text = str(raw).strip().lower()
            if text in ("any", "anytime", "any time"):
                return None
            if text in TIME_OF_DAY:
                lo, hi = TIME_OF_DAY[text]
                end = "24:00" if hi >= time(23, 59) else hi.strftime("%H:%M")
                return {"start": lo.strftime("%H:%M"), "end": end, "label": text}
            start, end = (part.strip() for part in text.replace("to", "-").split("-", 1))
            label = None
        lo_t, hi_t = _parse_hhmm(start), _parse_hhmm(end)
    except (KeyError, ValueError, TypeError) as exc:
        raise ValidationFailed(
            "time_window must be morning, afternoon, evening or HH:MM-HH:MM."
        ) from exc
    if lo_t >= hi_t:
        raise ValidationFailed("The time window must end after it starts.")
    out = {"start": lo_t.strftime("%H:%M"), "end": "24:00" if hi_t == time.max else end}
    if label:
        out["label"] = str(label)
    return out


def in_window(window: dict[str, Any] | None, local: time) -> bool:
    if not window:
        return True
    try:
        lo, hi = _parse_hhmm(str(window["start"])), _parse_hhmm(str(window["end"]))
    except (KeyError, ValueError):
        return True  # an unreadable window never blocks an offer
    return lo <= local < hi or (hi == time.max and local >= lo)


def window_label(window: dict[str, Any] | None) -> str:
    if not window:
        return "any time"
    return str(window.get("label") or f"{window['start']}-{window['end']}")


# --------------------------------------------------------------------------- views


@dataclass(frozen=True)
class EntryView:
    id: uuid.UUID
    patient_id: uuid.UUID
    appointment_id: uuid.UUID
    doctor_id: uuid.UUID
    earliest_date: date | None
    time_window: dict[str, Any] | None
    status: WaitlistEntryStatus
    joined_at: datetime

    @classmethod
    def of(cls, e: WaitlistEntry) -> EntryView:
        assert e.patient_id and e.appointment_id and e.doctor_id
        return cls(
            id=e.id,
            patient_id=e.patient_id,
            appointment_id=e.appointment_id,
            doctor_id=e.doctor_id,
            earliest_date=e.earliest_date,
            time_window=dict(e.time_window) if e.time_window else None,
            status=e.status,
            joined_at=e.created_at,
        )


@dataclass(frozen=True)
class OfferView:
    id: uuid.UUID
    entry_id: uuid.UUID
    patient_id: uuid.UUID
    appointment_id: uuid.UUID
    doctor_id: uuid.UUID
    slot_start: datetime
    lock_token: str
    status: WaitlistOfferStatus
    expires_at: datetime


def _offer_view(o: WaitlistOffer, e: WaitlistEntry) -> OfferView:
    assert o.entry_id and o.doctor_id and o.slot_start and o.expires_at
    assert e.patient_id and e.appointment_id
    return OfferView(
        id=o.id,
        entry_id=o.entry_id,
        patient_id=e.patient_id,
        appointment_id=e.appointment_id,
        doctor_id=o.doctor_id,
        slot_start=o.slot_start,
        lock_token=o.lock_token or "",
        status=o.status,
        expires_at=o.expires_at,
    )


class WaitlistService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        appointments: AppointmentService,
        wa: WhatsAppClient,
        *,
        patients: PatientService | None = None,
        directory: Directory | None = None,
        memory: MemoryService | None = None,
        offer_ttl_s: int = 600,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._appointments = appointments
        self._wa = wa
        self._patients = patients or PatientService(sessions)
        self._directory = directory or Directory(sessions)
        self._memory = memory
        self._cache = SlotCache(redis)
        self.offer_ttl_s = offer_ttl_s
        self._clock = clock

    @classmethod
    def for_agent(cls, deps: AgentDeps) -> WaitlistService:
        """Built from the agent's dependencies (tools and the OFFER_* payload handlers)."""
        return cls(
            deps.sessions,
            deps.redis,
            deps.appointments,
            deps.wa,
            patients=deps.patients,
            directory=deps.directory,
            memory=deps.memory,
            offer_ttl_s=deps.settings.offer_hold_ttl_s,
        )

    # ------------------------------------------------------------------ helpers

    @asynccontextmanager
    async def _mutex(self, key: str, *, wait_s: float = _MUTEX_WAIT_S) -> AsyncIterator[bool]:
        """Yield True once the mutex is held (waiting up to wait_s), else False."""
        mutex = Mutex(self._redis, key, ttl_s=60)
        deadline = asyncio.get_running_loop().time() + wait_s
        acquired = await mutex.acquire()
        while not acquired and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
            acquired = await mutex.acquire()
        try:
            yield acquired
        finally:
            if acquired:
                await mutex.release()

    @staticmethod
    def _slot_mutex_key(doctor_id: uuid.UUID, start: datetime) -> str:
        return f"lock:waitlist:slot:{doctor_id}:{start.astimezone(UTC).isoformat()}"

    @staticmethod
    def _offer_mutex_key(offer_id: uuid.UUID) -> str:
        return f"lock:waitlist:offer:{offer_id}"

    async def _recipient(self, patient_id: uuid.UUID) -> PatientView | None:
        """The patient if they have WhatsApp, else a guardian who does (dependants)."""
        try:
            patient = await self._patients.get(patient_id)
        except NotFound:
            return None
        if patient.phone:
            return patient
        for gid in await self._patients.guardians_of(patient_id):
            try:
                g = await self._patients.get(gid)
            except NotFound:
                continue
            if g.phone:
                return g
        return None

    async def _invalidate_day(self, doctor: DoctorView, start: datetime) -> None:
        await self._cache.invalidate(doctor.id, start.astimezone(ZoneInfo(doctor.timezone)).date())

    # ------------------------------------------------------------------ join / leave

    async def join(
        self,
        *,
        actor_id: uuid.UUID,
        appointment_id: uuid.UUID,
        hospital_scope: uuid.UUID | None,
        earliest_date: date | None = None,
        time_window: Any = None,
    ) -> EntryView:
        appt = await self.check_joinable(
            actor_id=actor_id,
            appointment_id=appointment_id,
            hospital_scope=hospital_scope,
            earliest_date=earliest_date,
        )
        window = normalize_window(time_window)
        existing = await self.active_entry_for_appointment(appt.id)
        if existing is not None:
            return existing  # idempotent replay
        async with self._sessions() as s:
            entry = WaitlistEntry(
                id=new_id(),
                patient_id=appt.patient_id,
                appointment_id=appt.id,
                doctor_id=appt.doctor_id,
                specialty=appt.specialty,
                earliest_date=earliest_date,
                time_window=window,
                status=WaitlistEntryStatus.ACTIVE,
                created_at=self._clock(),
            )
            s.add(entry)
            add_event(
                s,
                topic=WAITLIST_EVENTS,
                key=str(appt.patient_id),
                type=WAITLIST_JOINED,
                payload={
                    "entry_id": str(entry.id),
                    "patient_id": str(appt.patient_id),
                    "appointment_id": str(appt.id),
                    "doctor_id": str(appt.doctor_id),
                    "hospital_id": str(appt.hospital_id),
                },
                hospital_id=appt.hospital_id,
            )
            try:
                await s.commit()
            except IntegrityError:
                await s.rollback()
                again = await self.active_entry_for_appointment(appt.id)
                if again is None:
                    raise
                return again
            view = EntryView.of(entry)
        await self._redis.zadd(zset_key(view.doctor_id), {str(view.id): view.joined_at.timestamp()})
        log.info("waitlist_joined", entry_id=str(view.id), doctor_id=str(view.doctor_id))
        return view

    async def check_joinable(
        self,
        *,
        actor_id: uuid.UUID,
        appointment_id: uuid.UUID,
        hospital_scope: uuid.UUID | None,
        earliest_date: date | None = None,
    ) -> AppointmentView:
        appt = await self._appointments.get_for_actor(
            appointment_id, actor_id, hospital_scope=hospital_scope
        )
        if (
            appt.status != AppointmentStatus.CONFIRMED
            or appt.rescheduled_to is not None
            or appt.slot_start <= self._clock()
        ):
            raise InvalidState("Only an upcoming confirmed appointment can go on the waitlist.")
        if earliest_date is not None:
            local_day = appt.slot_start.astimezone(ZoneInfo(appt.timezone)).date()
            if earliest_date > local_day:
                raise ValidationFailed(
                    "The earliest date must be on or before the current appointment."
                )
        return appt

    async def active_entry_for_appointment(self, appointment_id: uuid.UUID) -> EntryView | None:
        async with self._sessions() as s:
            row = await s.scalar(
                select(WaitlistEntry).where(
                    WaitlistEntry.appointment_id == appointment_id,
                    WaitlistEntry.status == WaitlistEntryStatus.ACTIVE,
                )
            )
        return EntryView.of(row) if row else None

    async def entry_for_actor(
        self, entry_id: uuid.UUID, actor_id: uuid.UUID, *, hospital_scope: uuid.UUID | None
    ) -> EntryView:
        """The entry if the actor may manage its patient and its appointment is in scope."""
        async with self._sessions() as s:
            row = await s.get(WaitlistEntry, entry_id)
        if row is None:
            raise NotFound("I couldn't find that waitlist entry.")
        entry = EntryView.of(row)
        try:
            await self._appointments.get_for_actor(
                entry.appointment_id, actor_id, hospital_scope=hospital_scope
            )
        except NotFound as exc:
            raise NotFound("I couldn't find that waitlist entry.") from exc
        return entry

    async def leave(
        self, *, actor_id: uuid.UUID, entry_id: uuid.UUID, hospital_scope: uuid.UUID | None
    ) -> EntryView:
        entry = await self.entry_for_actor(entry_id, actor_id, hospital_scope=hospital_scope)
        if entry.status != WaitlistEntryStatus.ACTIVE:
            return entry  # idempotent
        await self._end_entry(entry.id, WaitlistEntryStatus.CANCELLED, event=WAITLIST_LEFT)
        return await self.entry_for_actor(entry_id, actor_id, hospital_scope=hospital_scope)

    async def _end_entry(
        self, entry_id: uuid.UUID, status: WaitlistEntryStatus, *, event: str | None = None
    ) -> None:
        """ACTIVE -> status, out of the sorted set; a PENDING offer for it is withdrawn
        (no message: the patient left or their appointment is gone) and passed on."""
        async with self._sessions() as s:
            row = await s.get(WaitlistEntry, entry_id, with_for_update=True)
            if row is None or row.status != WaitlistEntryStatus.ACTIVE:
                await s.rollback()
                return
            row.status = status
            if event is not None and row.patient_id is not None:
                add_event(
                    s,
                    topic=WAITLIST_EVENTS,
                    key=str(row.patient_id),
                    type=event,
                    payload={"entry_id": str(row.id), "patient_id": str(row.patient_id)},
                )
            doctor_id = row.doctor_id
            await s.commit()
        if doctor_id is not None:
            await self._redis.zrem(zset_key(doctor_id), str(entry_id))
        log.info("waitlist_entry_ended", entry_id=str(entry_id), status=status.value)
        async with self._sessions() as s:
            pending = (
                await s.scalars(
                    select(WaitlistOffer.id).where(
                        WaitlistOffer.entry_id == entry_id,
                        WaitlistOffer.status == WaitlistOfferStatus.PENDING,
                    )
                )
            ).all()
        for offer_id in pending:
            await self._finish_offer(offer_id, WaitlistOfferStatus.EXPIRED, event=None)

    async def on_appointment_gone(self, appointment_id: uuid.UUID) -> None:
        """`appointment.cancelled` / `appointment.rescheduled`: an entry for that appointment
        expires (an accepted offer has already made it FULFILLED, which is left alone)."""
        entry = await self.active_entry_for_appointment(appointment_id)
        if entry is not None:
            await self._end_entry(entry.id, WaitlistEntryStatus.EXPIRED)

    # ------------------------------------------------------------------ offers

    async def on_slot_freed(self, doctor_id: uuid.UUID, slot_start: datetime) -> uuid.UUID | None:
        return await self.offer_next(doctor_id, slot_start)

    async def offer_next(self, doctor_id: uuid.UUID, slot_start: datetime) -> uuid.UUID | None:
        """Offer the slot to the next eligible entry. Returns the PENDING offer's id (an
        existing one if the slot is already on offer), or None if nobody got it."""
        async with self._mutex(self._slot_mutex_key(doctor_id, slot_start)) as ok:
            if not ok:
                raise InvalidState("waitlist slot busy")  # consumer / job retries
            return await self._offer_next_locked(doctor_id, slot_start)

    async def _pending_for_slot(self, doctor_id: uuid.UUID, start: datetime) -> uuid.UUID | None:
        async with self._sessions() as s:
            return await s.scalar(
                select(WaitlistOffer.id).where(
                    WaitlistOffer.doctor_id == doctor_id,
                    WaitlistOffer.slot_start == start,
                    WaitlistOffer.status == WaitlistOfferStatus.PENDING,
                )
            )

    async def _candidates(self, doctor_id: uuid.UUID, start: datetime) -> list[EntryView]:
        """ACTIVE entries for the doctor in joined order, minus those already offered this
        slot (declined / expired ones move down the line, not back to the front)."""
        offered = select(WaitlistOffer.entry_id).where(
            WaitlistOffer.doctor_id == doctor_id, WaitlistOffer.slot_start == start
        )
        async with self._sessions() as s:
            rows = await s.scalars(
                select(WaitlistEntry)
                .where(
                    WaitlistEntry.doctor_id == doctor_id,
                    WaitlistEntry.status == WaitlistEntryStatus.ACTIVE,
                    WaitlistEntry.id.not_in(offered),
                )
                .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
            )
            return [EntryView.of(r) for r in rows]

    async def skip_reason(
        self, entry: EntryView, doctor: DoctorView, start: datetime, now: datetime
    ) -> str | None:
        """Why this entry should not get this slot (None = eligible). 'gone' means the
        entry's current appointment has passed or is no longer confirmed."""
        try:
            appt = await self._appointments.get_unscoped(entry.appointment_id)
        except NotFound:
            return "gone"
        if (
            appt.status != AppointmentStatus.CONFIRMED
            or appt.rescheduled_to is not None
            or appt.slot_start <= now
        ):
            return "gone"
        if start >= appt.slot_start:
            return "not_earlier"
        local = start.astimezone(ZoneInfo(doctor.timezone))
        if entry.earliest_date is not None and local.date() < entry.earliest_date:
            return "before_earliest_date"
        if not in_window(entry.time_window, local.time()):
            return "outside_window"
        if self._memory is not None:
            profile = await self._memory.ranking_profile(entry.patient_id)
            if profile.w("avoided_doctor", str(doctor.id), specialty=doctor.specialty) > 0:
                return "avoided_doctor"
        return None

    async def _offer_next_locked(self, doctor_id: uuid.UUID, start: datetime) -> uuid.UUID | None:
        existing = await self._pending_for_slot(doctor_id, start)
        if existing is not None:
            return existing  # one offer at a time per slot
        now = self._clock()
        try:
            doctor = await self._directory.get_doctor(doctor_id, include_inactive=True)
        except NotFound:
            return None
        if start < now + MIN_LEAD:
            return None
        for entry in await self._candidates(doctor_id, start):
            reason = await self.skip_reason(entry, doctor, start, now)
            if reason == "gone":
                await self._end_entry(entry.id, WaitlistEntryStatus.EXPIRED)
                continue
            if reason is not None:
                log.info("waitlist_candidate_skipped", entry_id=str(entry.id), reason=reason)
                continue
            try:
                hold = await self._appointments.hold(
                    doctor_id, start, hospital_scope=None, ttl_s=self.offer_ttl_s
                )
            except (SlotUnavailable, NotFound, HospitalUnavailable):
                log.info("waitlist_slot_not_free", doctor_id=str(doctor_id))
                return None  # someone booked it meanwhile, or the doctor is inactive
            offer_id = await self._create_offer(entry, doctor, start, hold.token, now)
            if offer_id is None:
                await self._appointments.release(doctor_id, start, hold.token)
                return await self._pending_for_slot(doctor_id, start)
            if await self._send_offer(offer_id, entry, doctor, start):
                return offer_id
            # Could not reach the patient: withdraw quietly and move down the line.
            await self._finish_offer(offer_id, WaitlistOfferStatus.EXPIRED, event=None, chain=False)
        await self._invalidate_day(doctor, start)  # back to the general pool
        log.info("waitlist_no_candidate", doctor_id=str(doctor_id), slot=start.isoformat())
        return None

    async def _create_offer(
        self,
        entry: EntryView,
        doctor: DoctorView,
        start: datetime,
        token: str,
        now: datetime,
    ) -> uuid.UUID | None:
        expires_at = now + timedelta(seconds=self.offer_ttl_s)
        async with self._sessions() as s:
            offer = WaitlistOffer(
                id=new_id(),
                entry_id=entry.id,
                doctor_id=doctor.id,
                slot_start=start,
                lock_token=token,
                status=WaitlistOfferStatus.PENDING,
                expires_at=expires_at,
            )
            s.add(offer)
            await s.flush()
            await schedule_job(
                s,
                job_type=OFFER_EXPIRE_JOB,
                payload={"offer_id": str(offer.id)},
                run_at=expires_at,
                dedupe_key=f"offer_expire:{offer.id}",
            )
            add_event(
                s,
                topic=WAITLIST_EVENTS,
                key=str(entry.patient_id),
                type=OFFER_CREATED,
                payload=self._offer_payload(offer.id, entry, doctor, start),
                hospital_id=doctor.hospital_id,
            )
            try:
                await s.commit()
            except IntegrityError:
                await s.rollback()
                return None
        log.info("waitlist_offer_created", offer_id=str(offer.id), entry_id=str(entry.id))
        return offer.id

    @staticmethod
    def _offer_payload(
        offer_id: uuid.UUID, entry: EntryView, doctor: DoctorView, start: datetime
    ) -> dict[str, Any]:
        return {
            "offer_id": str(offer_id),
            "entry_id": str(entry.id),
            "patient_id": str(entry.patient_id),
            "appointment_id": str(entry.appointment_id),
            "doctor_id": str(doctor.id),
            "hospital_id": str(doctor.hospital_id),
            "slot_start": start.astimezone(UTC).isoformat(),
        }

    async def _send_offer(
        self, offer_id: uuid.UUID, entry: EntryView, doctor: DoctorView, start: datetime
    ) -> bool:
        """Template params: [recipient first name, patient name, doctor, offered local time,
        hospital, current appointment local time, minutes to answer]."""
        recipient = await self._recipient(entry.patient_id)
        if recipient is None or not recipient.phone:
            log.warning("waitlist_offer_no_recipient", offer_id=str(offer_id))
            return False
        try:
            current = await self._appointments.get_unscoped(entry.appointment_id)
            if recipient.id == entry.patient_id:
                patient_name = recipient.name or recipient.first_name
            else:
                patient_name = (await self._patients.get(entry.patient_id)).name or "your family"
            async with self._sessions() as s:
                channel = await channel_for(s, doctor.hospital_id, recipient.phone)
            if channel is None:
                log.warning("waitlist_offer_no_channel", offer_id=str(offer_id))
                return False
            await self._wa.send_template(
                channel,
                recipient.phone,
                templates.WAITLIST_OFFER,
                recipient.preferred_language,
                [
                    recipient.first_name,
                    patient_name,
                    doctor.name,
                    _fmt(start, doctor.timezone),
                    doctor.hospital_name,
                    _fmt(current.slot_start, current.timezone),
                    str(max(1, self.offer_ttl_s // 60)),
                ],
                buttons_payloads=[f"OFFER_ACCEPT:{offer_id}", f"OFFER_DECLINE:{offer_id}"],
            )
        except Exception:
            log.exception("waitlist_offer_send_failed", offer_id=str(offer_id))
            return False
        log.info("waitlist_offer_sent", offer_id=str(offer_id), patient_id=str(entry.patient_id))
        return True

    async def get_offer(self, offer_id: uuid.UUID) -> OfferView | None:
        async with self._sessions() as s:
            row = await s.get(WaitlistOffer, offer_id)
            if row is None or row.entry_id is None:
                return None
            entry = await s.get(WaitlistEntry, row.entry_id)
            if entry is None:
                return None
            return _offer_view(row, entry)

    async def _finish_offer(
        self,
        offer_id: uuid.UUID,
        status: WaitlistOfferStatus,
        *,
        event: str | None,
        chain: bool = True,
    ) -> OfferView | None:
        """PENDING -> DECLINED / EXPIRED (+ event), release the hold, offer the slot to the
        next candidate. Returns the offer as it was, or None if it was no longer PENDING."""
        async with self._sessions() as s:
            row = await s.get(WaitlistOffer, offer_id, with_for_update=True)
            if row is None or row.status != WaitlistOfferStatus.PENDING or row.entry_id is None:
                await s.rollback()
                return None
            entry = await s.get(WaitlistEntry, row.entry_id)
            assert entry is not None
            view = _offer_view(row, entry)
            row.status = status
            if event is not None:
                doctor = await self._directory.get_doctor(view.doctor_id, include_inactive=True)
                add_event(
                    s,
                    topic=WAITLIST_EVENTS,
                    key=str(view.patient_id),
                    type=event,
                    payload=self._offer_payload(
                        view.id, EntryView.of(entry), doctor, view.slot_start
                    ),
                    hospital_id=doctor.hospital_id,
                )
            await s.commit()
        await self._appointments.release(view.doctor_id, view.slot_start, view.lock_token)
        log.info("waitlist_offer_closed", offer_id=str(offer_id), status=status.value)
        if chain:
            await self.offer_next(view.doctor_id, view.slot_start)
        return view

    # ------------------------------------------------------------------ answers

    async def _authorized(self, offer: OfferView | None, actor_id: uuid.UUID) -> bool:
        return offer is not None and await self._patients.can_act_for(actor_id, offer.patient_id)

    async def accept(self, offer_id: uuid.UUID, actor_id: uuid.UUID) -> str:
        async with self._mutex(self._offer_mutex_key(offer_id), wait_s=0.5) as ok:
            if not ok:
                return BUSY_REPLY
            offer = await self.get_offer(offer_id)
            if offer is None or not await self._authorized(offer, actor_id):
                return OFFER_GONE_REPLY
            if offer.status == WaitlistOfferStatus.ACCEPTED:
                return await self._accepted_reply(offer)  # double tap
            if offer.status != WaitlistOfferStatus.PENDING:
                return OFFER_EXPIRED_REPLY
            if self._clock() >= offer.expires_at:
                # The expiry job has not run yet. No offer.expired event: this reply already
                # tells the patient, and the event would send the expired template as well.
                await self._finish_offer(offer.id, WaitlistOfferStatus.EXPIRED, event=None)
                return OFFER_EXPIRED_REPLY
            current = await self._appointments.get_unscoped(offer.appointment_id)
            try:
                new = await self._appointments.reschedule(
                    action_id=offer.id,
                    appointment_id=offer.appointment_id,
                    actor_id=actor_id,
                    new_doctor_id=offer.doctor_id,
                    new_slot_start=offer.slot_start,
                    lock_token=offer.lock_token,
                    hospital_scope=current.hospital_id,
                    lock_ttl_s=self.offer_ttl_s,
                )
            except SlotUnavailable:
                await self._finish_offer(
                    offer.id, WaitlistOfferStatus.EXPIRED, event=None, chain=False
                )
                return TAKEN_REPLY
            except HospitalUnavailable:
                return HospitalUnavailable.user_message  # offer stays open; tap again
            except (InvalidState, NotFound, PermissionDenied):
                latest = await self._appointments.get_unscoped(offer.appointment_id)
                if latest.status == AppointmentStatus.CONFIRMED and latest.rescheduled_to is None:
                    return BUSY_REPLY  # the appointment is mid-change; offer stays open
                await self._end_entry(offer.entry_id, WaitlistEntryStatus.EXPIRED)
                return APPOINTMENT_GONE_REPLY
            await self._mark_accepted(offer)
            return self._confirmation(new)

    async def _mark_accepted(self, offer: OfferView) -> None:
        async with self._sessions() as s:
            row = await s.get(WaitlistOffer, offer.id, with_for_update=True)
            entry = await s.get(WaitlistEntry, offer.entry_id, with_for_update=True)
            assert row is not None and entry is not None
            row.status = WaitlistOfferStatus.ACCEPTED
            entry.status = WaitlistEntryStatus.FULFILLED
            doctor = await self._directory.get_doctor(offer.doctor_id, include_inactive=True)
            add_event(
                s,
                topic=WAITLIST_EVENTS,
                key=str(offer.patient_id),
                type=OFFER_ACCEPTED,
                payload=self._offer_payload(
                    offer.id, EntryView.of(entry), doctor, offer.slot_start
                ),
                hospital_id=doctor.hospital_id,
            )
            await s.commit()
        await self._redis.zrem(zset_key(offer.doctor_id), str(offer.entry_id))
        log.info("waitlist_offer_accepted", offer_id=str(offer.id))

    async def _accepted_reply(self, offer: OfferView) -> str:
        old = await self._appointments.get_unscoped(offer.appointment_id)
        if old.rescheduled_to is not None:
            return self._confirmation(await self._appointments.get_unscoped(old.rescheduled_to))
        return "You've already accepted that slot."

    @staticmethod
    def _confirmation(new: AppointmentView) -> str:
        branch = f" ({new.branch})" if new.branch else ""
        released = "will be released shortly" if new.old_cancel_pending else "has been released"
        return (
            f"Done! Your appointment with {new.doctor_name} is now "
            f"{_fmt(new.slot_start, new.timezone)}{branch}. Your earlier slot {released}."
        )

    async def decline(self, offer_id: uuid.UUID, actor_id: uuid.UUID) -> str:
        async with self._mutex(self._offer_mutex_key(offer_id), wait_s=0.5) as ok:
            if not ok:
                return BUSY_REPLY
            offer = await self.get_offer(offer_id)
            if offer is None or not await self._authorized(offer, actor_id):
                return OFFER_GONE_REPLY
            if offer.status == WaitlistOfferStatus.ACCEPTED:
                return await self._accepted_reply(offer)
            if offer.status != WaitlistOfferStatus.PENDING:
                return DECLINED_REPLY
            await self._finish_offer(offer.id, WaitlistOfferStatus.DECLINED, event=OFFER_DECLINED)
            return DECLINED_REPLY

    async def expire(self, offer_id: uuid.UUID) -> None:
        """`offer.expire` job. Raises while another path holds the offer, so it is retried."""
        async with self._mutex(self._offer_mutex_key(offer_id), wait_s=1.0) as ok:
            if not ok:
                raise InvalidState("offer busy")
            offer = await self.get_offer(offer_id)
            if offer is None or offer.status != WaitlistOfferStatus.PENDING:
                return
            if self._clock() < offer.expires_at - timedelta(seconds=1):
                raise InvalidState("offer not due yet")  # retried with backoff
            await self._finish_offer(offer.id, WaitlistOfferStatus.EXPIRED, event=OFFER_EXPIRED)
