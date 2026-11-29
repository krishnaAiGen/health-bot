"""Notification service (PRD 7.3): confirmations, reminders, cancellation notices, follow-ups.

Every proactive message is an approved template (`app.notifications.templates`); the only
free-text message here, the reschedule notice, goes through `SessionWindowClient` and is skipped
outside the 24 h window (the new appointment's confirmation template covers it).

Writes (reminder jobs, cancellations, follow-up jobs) go through the session the caller passes
in, so they commit with the consumer's `processed_events` marker or the scheduler job's DONE
status. Sends happen last, after those writes are staged: a failed send rolls them back and the
event/job is retried.

Template parameters (positional, as registered in Meta):
- appointment_confirmed / appointment_reminder / appointment_cancelled:
  [recipient first name, patient name, doctor name, local date-time, hospital name]
- follow_up_due: [recipient first name, patient name, specialty, local due date, hospital name]
- waitlist_offer_expired: [recipient first name]
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.models import AppointmentStatus
from app.appointments.service import AppointmentService, AppointmentView
from app.channel.models import MessageLog
from app.db import utcnow
from app.errors import NotFound
from app.hospitals.models import Channel
from app.hospitals.service import Directory
from app.memory.models import PatientPreference
from app.memory.service import MemoryService
from app.notifications import templates
from app.notifications.session_window import OutsideSessionWindow, SessionWindowClient
from app.patients.service import PatientService, PatientView
from app.scheduler.jobs import schedule_job
from app.scheduler.models import JobStatus, ScheduledJob

log = structlog.get_logger(__name__)

REMINDER_JOB = "notification.reminder"
FOLLOW_UP_SCAN_JOB = "notification.follow_up_scan"
FOLLOW_UP_JOB = "notification.follow_up"

DEFAULT_LEAD_HOURS = (24, 2)


def reminder_key(appointment_id: uuid.UUID | str, hours: int) -> str:
    return f"reminder:{appointment_id}:{hours}"


def follow_up_key(patient_id: uuid.UUID | str, specialty: str | None, last_visit: Any) -> str:
    return f"follow_up:{patient_id}:{specialty or 'any'}:{last_visit}"


def follow_up_scan_key(day: str) -> str:
    return f"follow_up_scan:{day}"


def _local(at: datetime, tz: str) -> datetime:
    return at.astimezone(ZoneInfo(tz))


def _when(at: datetime, tz: str) -> str:
    return _local(at, tz).strftime("%a %d %b, %I:%M %p")


async def channel_for(session: AsyncSession, hospital_id: uuid.UUID, phone: str) -> str | None:
    """The WhatsApp number to write from: the one the patient last wrote to that serves this
    hospital (its 24 h window is the one that is open), else the hospital's own number, else a
    network number. None if the hospital has no channel at all."""
    serving = or_(Channel.hospital_id == hospital_id, Channel.hospital_id.is_(None))
    phones = {phone, phone.lstrip("+")}
    last = await session.scalar(
        select(MessageLog.channel_id)
        .join(Channel, Channel.id == MessageLog.channel_id)
        .where(MessageLog.phone.in_(phones), MessageLog.direction == "inbound", serving)
        .order_by(MessageLog.created_at.desc())
        .limit(1)
    )
    if last:
        return last
    return await session.scalar(
        select(Channel.id).where(serving).order_by(Channel.hospital_id.is_(None), Channel.id)
    )


class NotificationService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        wa: SessionWindowClient,
        appointments: AppointmentService,
        *,
        patients: PatientService | None = None,
        directory: Directory | None = None,
        memory: MemoryService | None = None,
        default_lead_hours: tuple[int, ...] | list[int] = DEFAULT_LEAD_HOURS,
        follow_up_window_days: int = 7,
        follow_up_scan_hour_utc: int = 4,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._sessions = sessions
        self.wa = wa
        self._appointments = appointments
        self._patients = patients or PatientService(sessions)
        self._directory = directory or Directory(sessions)
        self._memory = memory
        self._default_hours = tuple(sorted(set(default_lead_hours), reverse=True))
        self._follow_up_window = timedelta(days=follow_up_window_days)
        self._scan_hour = follow_up_scan_hour_utc
        self._clock = clock

    # ------------------------------------------------------------------ recipients

    async def _recipient(
        self, patient_id: uuid.UUID, booked_by: uuid.UUID | None = None
    ) -> PatientView | None:
        """The patient if they have WhatsApp, else whoever booked for them, else a guardian
        (dependants have no phone)."""
        try:
            patient = await self._patients.get(patient_id)
        except NotFound:
            return None
        if patient.phone:
            return patient
        candidates: list[uuid.UUID] = []
        if booked_by is not None and booked_by != patient_id:
            candidates.append(booked_by)
        candidates += [g for g in await self._patients.guardians_of(patient_id) if g != booked_by]
        for cid in candidates:
            try:
                other = await self._patients.get(cid)
            except NotFound:
                continue
            if other.phone:
                return other
        return None

    async def _send_template(
        self,
        session: AsyncSession,
        *,
        hospital_id: uuid.UUID,
        recipient: PatientView,
        name: str,
        params: list[str],
    ) -> bool:
        assert recipient.phone is not None
        channel = await channel_for(session, hospital_id, recipient.phone)
        if channel is None:
            log.warning("notification_no_channel", hospital_id=str(hospital_id), template=name)
            return False
        await self.wa.send_template(
            channel, recipient.phone, name, recipient.preferred_language, params
        )
        log.info("notification_sent", template=name, patient_id=str(recipient.id))
        return True

    async def _appointment_params(self, view: AppointmentView, recipient: PatientView) -> list[str]:
        if view.patient_id == recipient.id:
            patient_name = recipient.name or recipient.first_name
        else:
            try:
                patient_name = (await self._patients.get(view.patient_id)).name or "your family"
            except NotFound:
                patient_name = "your family member"
        return [
            recipient.first_name,
            patient_name,
            view.doctor_name,
            _when(view.slot_start, view.timezone),
            view.hospital_name,
        ]

    # ------------------------------------------------------------------ reminders

    async def lead_hours(self, patient_id: uuid.UUID) -> tuple[int, ...]:
        """The patient's `reminder_lead_hours` preference (unscoped), else the default."""
        if self._memory is None:
            return self._default_hours
        for pref in await self._memory.list_preferences(patient_id):
            if pref.key == "reminder_lead_hours" and not pref.scope:
                raw = pref.value if isinstance(pref.value, list) else [pref.value]
                hours = sorted(
                    {int(h) for h in raw if isinstance(h, int) and 1 <= h <= 72}, reverse=True
                )
                if hours:
                    return tuple(hours)
        return self._default_hours

    async def schedule_reminders(self, session: AsyncSession, view: AppointmentView) -> list[int]:
        """Stage reminder jobs at start - h for each lead time still in the future."""
        now = self._clock()
        scheduled = []
        for hours in await self.lead_hours(view.patient_id):
            run_at = view.slot_start - timedelta(hours=hours)
            if run_at <= now:
                continue
            await schedule_job(
                session,
                job_type=REMINDER_JOB,
                payload={"appointment_id": str(view.id), "hours": hours},
                run_at=run_at,
                dedupe_key=reminder_key(view.id, hours),
            )
            scheduled.append(hours)
        return scheduled

    async def cancel_reminders(self, session: AsyncSession, appointment_id: uuid.UUID) -> int:
        """PENDING reminder jobs of the appointment → CANCELLED. A job the scheduler is running
        right now blocks this update until it commits, then is DONE and left alone."""
        result = await session.execute(
            update(ScheduledJob)
            .where(
                ScheduledJob.type == REMINDER_JOB,
                ScheduledJob.status == JobStatus.PENDING,
                ScheduledJob.dedupe_key.startswith(f"reminder:{appointment_id}:"),
            )
            .values(status=JobStatus.CANCELLED)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    # ------------------------------------------------------------------ appointment events

    async def on_booked(self, payload: dict[str, Any], session: AsyncSession) -> None:
        try:
            view = await self._appointments.get_unscoped(uuid.UUID(payload["appointment_id"]))
        except NotFound:
            return
        if view.status != AppointmentStatus.CONFIRMED:
            # Already cancelled/rescheduled by the time the event is handled: that later event
            # sends the notice; a confirmation and reminders now would be wrong.
            log.info("notification_booked_skipped", appointment_id=str(view.id))
            return
        await self.schedule_reminders(session, view)
        recipient = await self._recipient(view.patient_id, view.booked_by)
        if recipient is None:
            log.warning("notification_no_recipient", appointment_id=str(view.id))
            return
        await self._send_template(
            session,
            hospital_id=view.hospital_id,
            recipient=recipient,
            name=templates.APPOINTMENT_CONFIRMED,
            params=await self._appointment_params(view, recipient),
        )

    async def on_cancelled(self, payload: dict[str, Any], session: AsyncSession) -> None:
        appointment_id = uuid.UUID(payload["appointment_id"])
        await self.cancel_reminders(session, appointment_id)
        try:
            view = await self._appointments.get_unscoped(appointment_id)
        except NotFound:
            return
        recipient = await self._recipient(view.patient_id, view.booked_by)
        if recipient is None:
            return
        await self._send_template(
            session,
            hospital_id=view.hospital_id,
            recipient=recipient,
            name=templates.APPOINTMENT_CANCELLED,
            params=await self._appointment_params(view, recipient),
        )

    async def on_rescheduled(self, payload: dict[str, Any], session: AsyncSession) -> None:
        """The old appointment: cancel its reminders; the new one already got a confirmation
        template from its own `appointment.booked`, so the notice is free text and only goes
        inside the 24 h window."""
        appointment_id = uuid.UUID(payload["appointment_id"])
        await self.cancel_reminders(session, appointment_id)
        try:
            old = await self._appointments.get_unscoped(appointment_id)
        except NotFound:
            return
        recipient = await self._recipient(old.patient_id, old.booked_by)
        if recipient is None or recipient.phone is None:
            return
        text = (
            f"Your appointment with {old.doctor_name} on {_when(old.slot_start, old.timezone)} "
            "has been replaced by the new one we just confirmed."
        )
        new_id = payload.get("new_appointment_id")
        if new_id:
            try:
                new = await self._appointments.get_unscoped(uuid.UUID(str(new_id)))
                text = (
                    f"Your appointment with {old.doctor_name} has moved from "
                    f"{_when(old.slot_start, old.timezone)} to "
                    f"{_when(new.slot_start, new.timezone)} with {new.doctor_name}."
                )
            except NotFound:
                pass
        channel = await channel_for(session, old.hospital_id, recipient.phone)
        if channel is None:
            return
        try:
            await self.wa.send_text(channel, recipient.phone, text)
        except OutsideSessionWindow:
            log.info("reschedule_notice_skipped_outside_window", appointment_id=str(old.id))

    # ------------------------------------------------------------------ jobs

    async def send_reminder(self, payload: dict[str, Any], session: AsyncSession) -> None:
        """Job handler for REMINDER_JOB. Re-checks the appointment: a cancel whose event has
        not been handled yet still stops the reminder."""
        try:
            view = await self._appointments.get_unscoped(uuid.UUID(payload["appointment_id"]))
        except NotFound:
            return
        if (
            view.status != AppointmentStatus.CONFIRMED
            or view.rescheduled_to is not None
            or view.slot_start <= self._clock()
        ):
            log.info("reminder_skipped", appointment_id=str(view.id), status=view.status.value)
            return
        recipient = await self._recipient(view.patient_id, view.booked_by)
        if recipient is None:
            return
        await self._send_template(
            session,
            hospital_id=view.hospital_id,
            recipient=recipient,
            name=templates.APPOINTMENT_REMINDER,
            params=await self._appointment_params(view, recipient),
        )

    def _next_scan_at(self, now: datetime) -> datetime:
        today = datetime.combine(now.date(), time(self._scan_hour), tzinfo=UTC)
        return today if today > now else today + timedelta(days=1)

    async def ensure_follow_up_scan(self, session: AsyncSession) -> None:
        """Seed the daily follow-up scan (idempotent: one job per UTC day). The scan schedules
        the next day's scan itself."""
        now = self._clock().astimezone(UTC)
        today_at = datetime.combine(now.date(), time(self._scan_hour), tzinfo=UTC)
        await schedule_job(
            session,
            job_type=FOLLOW_UP_SCAN_JOB,
            payload={},
            run_at=max(now, today_at),
            dedupe_key=follow_up_scan_key(now.date().isoformat()),
        )

    async def scan_follow_ups(self, payload: dict[str, Any], session: AsyncSession) -> None:
        """Daily job (FR-17, PRD 6.4): stage a FOLLOW_UP_JOB for every opted-in patient whose
        `follow_up_cycle_days` makes a visit due within the window and who has no upcoming
        appointment for it. The dedupe key (patient, specialty, last visit) makes it once per
        cycle."""
        now = self._clock()
        nxt = self._next_scan_at(now.astimezone(UTC))
        await schedule_job(
            session,
            job_type=FOLLOW_UP_SCAN_JOB,
            payload={},
            run_at=nxt,
            dedupe_key=follow_up_scan_key(nxt.date().isoformat()),
        )
        if self._memory is None:
            return
        candidates = list(
            await session.scalars(
                select(PatientPreference.patient_id)
                .where(PatientPreference.key == "follow_up_cycle_days")
                .distinct()
            )
        )
        for patient_id in candidates:
            try:
                due_list = await self.due_follow_ups(patient_id, now)
            except Exception:  # one bad profile must not block everyone's follow-ups
                log.exception("follow_up_check_failed", patient_id=str(patient_id))
                continue
            for due in due_list:
                await schedule_job(
                    session,
                    job_type=FOLLOW_UP_JOB,
                    payload=due,
                    run_at=now,
                    dedupe_key=follow_up_key(patient_id, due["specialty"], due["last_visit_id"]),
                )

    async def due_follow_ups(self, patient_id: uuid.UUID, now: datetime) -> list[dict[str, Any]]:
        """Follow-ups due for one patient. Reads are consent-gated by the Memory service."""
        if self._memory is None or not await self._memory.has_consent(patient_id):
            return []
        prefs = [
            p
            for p in await self._memory.list_preferences(patient_id, now=now)
            if p.key == "follow_up_cycle_days" and isinstance(p.value, int)
        ]
        if not prefs:
            return []
        upcoming = await self._appointments.list_upcoming(patient_id, include_family=False, now=now)
        history = [
            v for v in await self._appointments.booking_history(patient_id) if v.start <= now
        ]
        out: list[dict[str, Any]] = []
        for pref in prefs:
            specialty = pref.scope.get("specialty") or None
            if any(specialty is None or a.specialty == specialty for a in upcoming):
                continue
            visits = [v for v in history if specialty is None or v.specialty == specialty]
            if not visits:
                continue
            last = max(visits, key=lambda v: v.start)
            cycle = timedelta(days=int(pref.value))
            due_at = last.start + cycle
            # Due within the window, and not so overdue that a whole cycle has passed since
            # (that cycle's follow-up was either sent or the patient has lapsed).
            if due_at > now + self._follow_up_window or due_at + cycle < now:
                continue
            out.append(
                {
                    "patient_id": str(patient_id),
                    "specialty": specialty,
                    "last_visit_id": str(last.appointment_id),
                    "hospital_id": str(last.hospital_id),
                    "timezone": last.timezone,
                    "due_at": due_at.astimezone(UTC).isoformat(),
                }
            )
        return out

    async def send_follow_up(self, payload: dict[str, Any], session: AsyncSession) -> None:
        """Job handler for FOLLOW_UP_JOB. Re-checks consent and upcoming appointments."""
        patient_id = uuid.UUID(payload["patient_id"])
        specialty = payload.get("specialty")
        if self._memory is None or not await self._memory.has_consent(patient_id):
            return
        upcoming = await self._appointments.list_upcoming(
            patient_id, include_family=False, now=self._clock()
        )
        if any(specialty is None or a.specialty == specialty for a in upcoming):
            return
        recipient = await self._recipient(patient_id)
        if recipient is None:
            return
        hospital_id = uuid.UUID(payload["hospital_id"])
        try:
            hospital_name = (await self._directory.get_hospital(hospital_id)).name
        except NotFound:
            return
        patient_name = recipient.name or recipient.first_name
        if recipient.id != patient_id:
            patient_name = (await self._patients.get(patient_id)).name or "your family member"
        due_at = datetime.fromisoformat(payload["due_at"])
        await self._send_template(
            session,
            hospital_id=hospital_id,
            recipient=recipient,
            name=templates.FOLLOW_UP_DUE,
            params=[
                recipient.first_name,
                patient_name,
                specialty or "follow-up",
                _local(due_at, payload.get("timezone") or "UTC").strftime("%a %d %b"),
                hospital_name,
            ],
        )

    # ------------------------------------------------------------------ waitlist events

    async def on_offer_expired(self, payload: dict[str, Any], session: AsyncSession) -> None:
        """`offer.expired` (phase 6): tell the patient the held slot was released. Expects
        `patient_id` and `hospital_id` in the payload; anything else is ignored."""
        if "patient_id" not in payload or "hospital_id" not in payload:
            log.warning("offer_expired_payload_incomplete", keys=sorted(payload))
            return
        recipient = await self._recipient(uuid.UUID(str(payload["patient_id"])))
        if recipient is None:
            return
        await self._send_template(
            session,
            hospital_id=uuid.UUID(str(payload["hospital_id"])),
            recipient=recipient,
            name=templates.WAITLIST_OFFER_EXPIRED,
            params=[recipient.first_name],
        )
