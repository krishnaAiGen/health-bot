"""join_waitlist / leave_waitlist (PRD 5): confirmed writes. Identity and hospital scope come
from ToolContext, never from LLM arguments."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from pydantic import BaseModel, Field

from app.errors import InvalidState, NotFound, ValidationFailed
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
from app.waitlist.models import WaitlistEntryStatus
from app.waitlist.service import WaitlistService, normalize_window, window_label


def _service(ctx: ToolContext) -> WaitlistService:
    return WaitlistService.for_agent(ctx.deps)


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationFailed("earliest_date must be YYYY-MM-DD.") from exc


class JoinWaitlist(AgentTool):
    name = "join_waitlist"
    kind = ToolKind.WRITE
    description = (
        "Put an upcoming appointment (appointment_id from list_my_appointments) on the "
        "waitlist for an earlier slot with the same doctor. If one frees up the patient gets "
        "a WhatsApp offer to accept within 10 minutes. Optional earliest_date (YYYY-MM-DD) and "
        "time_window (morning/afternoon/evening or HH:MM-HH:MM). The system asks the patient "
        "to confirm."
    )

    class Args(BaseModel):
        appointment_id: str
        earliest_date: str | None = Field(None, description="YYYY-MM-DD, local date")
        time_window: str | None = Field(
            None, description="morning, afternoon, evening or HH:MM-HH:MM"
        )

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        svc = _service(ctx)
        earliest = _parse_date(args.earliest_date)
        window = normalize_window(args.time_window)
        appt = await svc.check_joinable(
            actor_id=ctx.patient_id,
            appointment_id=parse_uuid(args.appointment_id, "appointment"),
            hospital_scope=ctx.hospital_id,
            earliest_date=earliest,
        )
        if await svc.active_entry_for_appointment(appt.id) is not None:
            raise InvalidState("That appointment is already on the waitlist.")
        conditions = [window_label(window)]
        if earliest is not None:
            conditions.append(f"from {earliest.strftime('%a %-d %b')}")
        summary = (
            f"Please confirm: join the waitlist for an earlier slot with {appt.doctor_name} "
            f"(current appointment {fmt_local(appt.slot_start, appt.timezone)}), "
            f"{', '.join(conditions)}. If one opens up you'll get 10 minutes to accept it."
        )
        return Prepared(
            summary=summary,
            args={
                "appointment_id": str(appt.id),
                "earliest_date": earliest.isoformat() if earliest else None,
                "time_window": window,
            },
        )

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        entry = await _service(ctx).join(
            actor_id=ctx.patient_id,
            appointment_id=uuid.UUID(args["appointment_id"]),
            hospital_scope=ctx.hospital_id,
            earliest_date=_parse_date(args.get("earliest_date")),
            time_window=args.get("time_window"),
        )
        return ToolOutput(
            as_json(
                {
                    "waitlist_entry_id": str(entry.id),
                    "appointment_id": str(entry.appointment_id),
                    "time_window": window_label(entry.time_window),
                    "earliest_date": entry.earliest_date,
                    "status": "on_waitlist",
                }
            )
        )


class LeaveWaitlist(AgentTool):
    name = "leave_waitlist"
    kind = ToolKind.WRITE
    description = (
        "Take an appointment off the waitlist: waitlist_entry_id from join_waitlist, or the "
        "appointment_id it was for. The current appointment is kept. The system asks the "
        "patient to confirm."
    )

    class Args(BaseModel):
        waitlist_entry_id: str | None = None
        appointment_id: str | None = None

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        svc = _service(ctx)
        if args.waitlist_entry_id:
            entry_id = parse_uuid(args.waitlist_entry_id, "waitlist entry")
        elif args.appointment_id:
            appt = await ctx.deps.appointments.get_for_actor(
                parse_uuid(args.appointment_id, "appointment"),
                ctx.patient_id,
                hospital_scope=ctx.hospital_id,
            )
            found = await svc.active_entry_for_appointment(appt.id)
            if found is None:
                raise NotFound("That appointment is not on the waitlist.")
            entry_id = found.id
        else:
            raise ValidationFailed("Give waitlist_entry_id or appointment_id.")
        entry = await svc.entry_for_actor(entry_id, ctx.patient_id, hospital_scope=ctx.hospital_id)
        if entry.status != WaitlistEntryStatus.ACTIVE:
            raise InvalidState("That waitlist entry is no longer active.")
        appt = await ctx.deps.appointments.get_unscoped(entry.appointment_id)
        summary = (
            f"Please confirm: stop looking for an earlier slot with {appt.doctor_name}. "
            f"The appointment on {fmt_local(appt.slot_start, appt.timezone)} is kept."
        )
        return Prepared(summary=summary, args={"waitlist_entry_id": str(entry.id)})

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        entry = await _service(ctx).leave(
            actor_id=ctx.patient_id,
            entry_id=uuid.UUID(args["waitlist_entry_id"]),
            hospital_scope=ctx.hospital_id,
        )
        return ToolOutput(
            as_json({"waitlist_entry_id": str(entry.id), "status": entry.status.value.lower()})
        )


TOOLS: tuple[type[AgentTool], ...] = (JoinWaitlist, LeaveWaitlist)
