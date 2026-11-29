"""Registers the job handlers of earlier phases. The scheduler worker (phase 5) calls
`register_all(...)` once at start-up with the process's services."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.service import (
    RECONCILE_HELD_JOB,
    RESCHEDULE_RETRY_JOB,
    AppointmentService,
)
from app.memory.jobs import conversation_ended_job
from app.memory.service import CONVERSATION_ENDED_JOB
from app.scheduler.jobs import register_job


def register_all(appointments: AppointmentService) -> None:
    async def reconcile(payload: dict[str, Any], session: AsyncSession) -> None:
        await appointments.reconcile_held(uuid.UUID(payload["appointment_id"]))

    async def complete_reschedule(payload: dict[str, Any], session: AsyncSession) -> None:
        await appointments.complete_reschedule(
            uuid.UUID(payload["old_id"]), uuid.UUID(payload["action_id"])
        )

    register_job(RECONCILE_HELD_JOB, reconcile)
    register_job(RESCHEDULE_RETRY_JOB, complete_reschedule)
    register_job(CONVERSATION_ENDED_JOB, conversation_ended_job)
