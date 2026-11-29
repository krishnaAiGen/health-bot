"""Registers the job handlers of earlier phases. The scheduler worker (phase 5) calls
`register_all(...)` once at start-up with the process's services."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import HandoffTicket
from app.appointments.service import (
    RECONCILE_HELD_JOB,
    RESCHEDULE_RETRY_JOB,
    AppointmentService,
)
from app.db import new_id
from app.memory.jobs import conversation_ended_job
from app.memory.service import CONVERSATION_ENDED_JOB
from app.scheduler.jobs import register_job


async def _ticket(session: AsyncSession, reason: str) -> None:
    session.add(HandoffTicket(id=new_id(), thread_id="system", reason=reason[:500]))


def register_all(appointments: AppointmentService) -> None:
    async def reconcile(payload: dict[str, Any], session: AsyncSession) -> None:
        await appointments.reconcile_held(uuid.UUID(payload["appointment_id"]))

    async def complete_reschedule(payload: dict[str, Any], session: AsyncSession) -> None:
        await appointments.complete_reschedule(
            uuid.UUID(payload["old_id"]), uuid.UUID(payload["action_id"])
        )

    async def reconcile_given_up(payload: dict[str, Any], session: AsyncSession) -> None:
        appt_id = uuid.UUID(payload["appointment_id"])
        await appointments.abandon_unreconciled(appt_id)
        await _ticket(session, f"booking {appt_id} could not be confirmed with the hospital")

    async def reschedule_given_up(payload: dict[str, Any], session: AsyncSession) -> None:
        await _ticket(session, f"old appointment {payload['old_id']} still booked at the hospital")

    # A hospital outage can outlast the default 5 attempts (~8 min); these keep trying for
    # hours (backoff capped by SCHEDULER_BACKOFF_MAX_S) and then hand over to a person.
    register_job(RECONCILE_HELD_JOB, reconcile, max_attempts=12, on_failed=reconcile_given_up)
    register_job(
        RESCHEDULE_RETRY_JOB,
        complete_reschedule,
        max_attempts=30,
        on_failed=reschedule_given_up,
    )
    register_job(CONVERSATION_ENDED_JOB, conversation_ended_job)
