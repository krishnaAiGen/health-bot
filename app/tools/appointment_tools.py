"""Doctor search, slots, appointments: read tools and the three confirmed write tools."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.appointments.models import AppointmentStatus
from app.appointments.ranking import score_doctor
from app.appointments.service import AppointmentView, AvailableSlot, decode_slot_id
from app.errors import InvalidState, SlotUnavailable, ValidationFailed
from app.tools.base import (
    AgentTool,
    Prepared,
    ToolContext,
    ToolKind,
    ToolOutput,
    as_json,
    fmt_local,
    parse_uuid,
)

DEFAULT_RANGE_DAYS = 7


def slot_json(s: AvailableSlot) -> dict[str, Any]:
    return {
        "slot_id": s.slot_id,
        "doctor": s.doctor_name,
        "when": fmt_local(s.start, s.timezone),
        "branch": s.branch,
    }


def appt_json(a: AppointmentView) -> dict[str, Any]:
    return {
        "appointment_id": str(a.id),
        "person": a.person_label,
        "doctor": a.doctor_name,
        "doctor_id": str(a.doctor_id),
        "specialty": a.specialty,
        "when": fmt_local(a.slot_start, a.timezone),
        "branch": a.branch,
        "hospital": a.hospital_name,
        "status": a.status.value,
    }


async def _alternatives(ctx: ToolContext, doctor_id: uuid.UUID, around: datetime) -> list[Any]:
    try:
        profile = await ctx.deps.ranking_profile(ctx.subject_id)
        alts = await ctx.deps.appointments.alternatives(
            doctor_id, around, hospital_scope=ctx.hospital_id, profile=profile
        )
    except Exception:
        return []
    return [slot_json(s) for s in alts]


async def _taken(ctx: ToolContext, doctor_id: uuid.UUID, start: datetime) -> SlotUnavailable:
    return SlotUnavailable(
        "That slot was just taken.",
        data={"alternatives": await _alternatives(ctx, doctor_id, start)},
    )


async def _person_label(ctx: ToolContext, patient_id: uuid.UUID) -> str:
    if patient_id == ctx.patient_id:
        return "you"
    person = await ctx.deps.patients.get(patient_id)
    return person.name or "your family member"


# --------------------------------------------------------------------------- read tools


class SearchDoctors(AgentTool):
    name = "search_doctors"
    kind = ToolKind.READ
    description = (
        "Find doctors by specialty (e.g. 'cardiology' or plain words like 'heart'), name, "
        "gender or language. Use before showing slots when you don't have a doctor_id yet. "
        "Results are already ranked by the patient's preferences; present them in order."
    )

    class Args(BaseModel):
        specialty: str | None = Field(None, description="Specialty or body part, e.g. 'skin'")
        name: str | None = Field(None, description="Doctor's name, e.g. 'Sharma'")
        gender: Literal["male", "female"] | None = None
        language: str | None = Field(None, description="ISO code the doctor speaks, e.g. 'hi'")
        hospital_id: str | None = Field(
            None, description="Only on a network number, from list_hospitals"
        )

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        scope: list[uuid.UUID] | None
        if ctx.hospital_id is not None:
            scope = [ctx.hospital_id]  # the channel decides; an LLM hospital_id is ignored
        elif args.hospital_id:
            scope = [parse_uuid(args.hospital_id, "hospital")]
        else:
            scope = None
        doctors = await ctx.deps.directory.search_doctors(
            hospital_ids=scope,
            specialty=args.specialty,
            name=args.name,
            gender=args.gender,
            language=args.language,
        )
        profile = await ctx.deps.ranking_profile(ctx.subject_id)
        ranked = sorted(doctors, key=lambda d: (-score_doctor(d, profile), d.name))[:5]
        return ToolOutput(
            as_json(
                {
                    "doctors": [
                        {
                            "doctor_id": str(d.id),
                            "name": d.name,
                            "specialty": d.specialty,
                            "hospital": d.hospital_name,
                            "branch": d.branch,
                            "languages": list(d.languages),
                        }
                        for d in ranked
                    ]
                }
            )
        )


class GetAvailableSlots(AgentTool):
    name = "get_available_slots"
    kind = ToolKind.READ
    description = (
        "Free slots for one doctor between two dates (inclusive, max 14 days). Returns the top 3 "
        "ranked for this patient plus how many more exist. Offer these exact slots; never invent "
        "times. Dates are YYYY-MM-DD in the hospital's local time."
    )

    class Args(BaseModel):
        doctor_id: str
        date_from: date | None = Field(None, description="Defaults to today")
        date_to: date | None = Field(None, description="Defaults to date_from + 6 days")
        time_of_day: Literal["morning", "afternoon", "evening"] | None = None

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        doctor_id = parse_uuid(args.doctor_id, "doctor")
        today = ctx.today()
        date_from = max(args.date_from or today, today)
        # No end date: search a week, so "tomorrow" with nothing free still finds the next day.
        date_to = max(args.date_to or date_from + timedelta(days=DEFAULT_RANGE_DAYS - 1), date_from)
        profile = await ctx.deps.ranking_profile(ctx.subject_id)
        result = await ctx.deps.appointments.get_available_slots(
            doctor_id,
            date_from,
            date_to,
            hospital_scope=ctx.hospital_id,
            time_of_day=args.time_of_day,
            profile=profile,
        )
        payload: dict[str, Any] = {
            "slots": [slot_json(s) for s in result.slots],
            "more_available": result.more_available,
            # Tell the patient only what was actually searched.
            "searched": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        }
        if not result.slots:
            payload["note"] = (
                f"No free slots from {date_from.isoformat()} to {date_to.isoformat()} only. "
                "Say exactly that range; offer to check later dates or another doctor."
            )
        return ToolOutput(as_json(payload))


class ListMyAppointments(AgentTool):
    name = "list_my_appointments"
    kind = ToolKind.READ
    description = (
        "The patient's upcoming appointments, including family members they manage, each "
        "labelled by person. Use before cancelling or rescheduling to get the appointment_id."
    )

    class Args(BaseModel):
        include_family: bool = True

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        appts = await ctx.deps.appointments.list_upcoming(
            ctx.patient_id, include_family=args.include_family, hospital_scope=ctx.hospital_id
        )
        return ToolOutput(as_json({"appointments": [appt_json(a) for a in appts]}))


class ListHospitals(AgentTool):
    name = "list_hospitals"
    kind = ToolKind.READ
    description = "Hospitals on this WhatsApp number, optionally filtered by city or specialty."

    class Args(BaseModel):
        city: str | None = None
        specialty: str | None = None

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        if ctx.hospital_id is not None:
            hospitals = [await ctx.deps.directory.get_hospital(ctx.hospital_id)]
        else:
            hospitals = await ctx.deps.directory.list_hospitals(
                city=args.city, specialty=args.specialty
            )
        return ToolOutput(
            as_json(
                {
                    "hospitals": [
                        {"hospital_id": str(h.id), "name": h.name, "city": h.city}
                        for h in hospitals
                    ]
                }
            )
        )


# --------------------------------------------------------------------------- write tools


class BookAppointment(AgentTool):
    name = "book_appointment"
    kind = ToolKind.WRITE
    description = (
        "Book a slot_id from get_available_slots for the current person (the patient, or the "
        "family member chosen with select_family_member). The system asks the patient to "
        "confirm; do not ask for confirmation yourself."
    )

    class Args(BaseModel):
        slot_id: str
        reason: str | None = Field(
            None, max_length=200, description="Visit type only, e.g. 'follow-up'. No symptoms."
        )

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        doctor_id, start = decode_slot_id(args.slot_id)
        try:
            hold = await ctx.deps.appointments.hold(
                doctor_id, start, hospital_scope=ctx.hospital_id
            )
        except SlotUnavailable:
            raise await _taken(ctx, doctor_id, start) from None
        doctor = await ctx.deps.directory.get_doctor(doctor_id)
        who = await _person_label(ctx, ctx.subject_id)
        summary = (
            f"Please confirm: {doctor.name} ({doctor.specialty}), "
            f"{fmt_local(start, doctor.timezone)}, {doctor.branch} branch, "
            f"for {'you' if who == 'you' else who}."
        )
        return Prepared(
            summary=summary,
            args={
                "doctor_id": str(doctor_id),
                "start": start.isoformat(),
                "patient_id": str(ctx.subject_id),
                "reason": args.reason,
            },
            lock_token=hold.token,
        )

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        doctor_id, start = uuid.UUID(args["doctor_id"]), datetime.fromisoformat(args["start"])
        try:
            appt = await ctx.deps.appointments.book(
                action_id=action_id,
                patient_id=uuid.UUID(args["patient_id"]),
                booked_by=ctx.patient_id,
                doctor_id=doctor_id,
                slot_start=start,
                lock_token=lock_token or "",
                hospital_scope=ctx.hospital_id,
                reason=args.get("reason"),
            )
        except SlotUnavailable:
            raise await _taken(ctx, doctor_id, start) from None
        out = appt_json(appt) | {"status": "booked"}
        out["person"] = await _person_label(ctx, appt.patient_id)
        return ToolOutput(as_json(out))

    async def abandon(self, ctx: ToolContext, args: dict[str, Any], lock_token: str | None) -> None:
        if lock_token:
            await ctx.deps.appointments.release(
                uuid.UUID(args["doctor_id"]), datetime.fromisoformat(args["start"]), lock_token
            )


class CancelAppointment(AgentTool):
    name = "cancel_appointment"
    kind = ToolKind.WRITE
    description = (
        "Cancel one upcoming appointment by appointment_id from list_my_appointments. If the "
        "patient has several and hasn't said which, ask first. The system asks to confirm."
    )

    class Args(BaseModel):
        appointment_id: str
        reason: str | None = Field(None, max_length=200)

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        appt = await ctx.deps.appointments.get_for_actor(
            parse_uuid(args.appointment_id, "appointment"),
            ctx.patient_id,
            hospital_scope=ctx.hospital_id,
        )
        if appt.status != AppointmentStatus.CONFIRMED or appt.rescheduled_to is not None:
            raise InvalidState("That appointment can no longer be cancelled.")
        who = await _person_label(ctx, appt.patient_id)
        owner = "your" if who == "you" else f"{who}'s"
        summary = (
            f"Please confirm: cancel {owner} appointment with {appt.doctor_name} on "
            f"{fmt_local(appt.slot_start, appt.timezone)}."
        )
        return Prepared(
            summary=summary, args={"appointment_id": str(appt.id), "reason": args.reason}
        )

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        appt = await ctx.deps.appointments.cancel(
            action_id=action_id,
            appointment_id=uuid.UUID(args["appointment_id"]),
            actor_id=ctx.patient_id,
            hospital_scope=ctx.hospital_id,
            reason=args.get("reason"),
        )
        return ToolOutput(as_json(appt_json(appt) | {"status": "cancelled"}))


class RescheduleAppointment(AgentTool):
    name = "reschedule_appointment"
    kind = ToolKind.WRITE
    description = (
        "Move an appointment (appointment_id from list_my_appointments) to new_slot_id from "
        "get_available_slots. The new slot is booked before the old one is released. The "
        "system asks the patient to confirm."
    )

    class Args(BaseModel):
        appointment_id: str
        new_slot_id: str

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        appt = await ctx.deps.appointments.get_for_actor(
            parse_uuid(args.appointment_id, "appointment"),
            ctx.patient_id,
            hospital_scope=ctx.hospital_id,
        )
        if appt.status != AppointmentStatus.CONFIRMED or appt.rescheduled_to is not None:
            raise InvalidState("That appointment can no longer be rescheduled.")
        doctor_id, start = decode_slot_id(args.new_slot_id)
        if doctor_id == appt.doctor_id and start == appt.slot_start:
            raise ValidationFailed("That's the same time as the current appointment.")
        try:
            hold = await ctx.deps.appointments.hold(
                doctor_id, start, hospital_scope=ctx.hospital_id
            )
        except SlotUnavailable:
            raise await _taken(ctx, doctor_id, start) from None
        doctor = await ctx.deps.directory.get_doctor(doctor_id)
        summary = (
            f"Please confirm: move the appointment with {appt.doctor_name} from "
            f"{fmt_local(appt.slot_start, appt.timezone)} to {doctor.name}, "
            f"{fmt_local(start, doctor.timezone)} ({doctor.branch})."
        )
        return Prepared(
            summary=summary,
            args={
                "appointment_id": str(appt.id),
                "doctor_id": str(doctor_id),
                "start": start.isoformat(),
            },
            lock_token=hold.token,
        )

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        doctor_id, start = uuid.UUID(args["doctor_id"]), datetime.fromisoformat(args["start"])
        try:
            new = await ctx.deps.appointments.reschedule(
                action_id=action_id,
                appointment_id=uuid.UUID(args["appointment_id"]),
                actor_id=ctx.patient_id,
                new_doctor_id=doctor_id,
                new_slot_start=start,
                lock_token=lock_token or "",
                hospital_scope=ctx.hospital_id,
            )
        except SlotUnavailable:
            raise await _taken(ctx, doctor_id, start) from None
        out = appt_json(new) | {"status": "rescheduled"}
        if new.old_cancel_pending:
            out["note"] = "The new time is booked; the old slot will be released shortly."
        return ToolOutput(as_json(out))

    async def abandon(self, ctx: ToolContext, args: dict[str, Any], lock_token: str | None) -> None:
        if lock_token:
            await ctx.deps.appointments.release(
                uuid.UUID(args["doctor_id"]), datetime.fromisoformat(args["start"]), lock_token
            )
