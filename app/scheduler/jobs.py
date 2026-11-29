"""Scheduled-job contract shared by every module (extension point for phases 5-9).

Modules register a handler per job `type`; the scheduler worker (phase 5) claims due rows with
FOR UPDATE SKIP LOCKED and calls the handler inside the claiming transaction. A handler that
raises is retried with backoff (max 5); writes it makes through `session` commit together with
the job's DONE status. Handlers must be idempotent: a job can run more than once.

Job types already queued by earlier phases:
- appointment.reconcile_held       {"appointment_id"}        (reconcile_held)
- appointment.complete_reschedule  {"old_id", "action_id"}  (complete_reschedule)
- conversation.ended               {"patient_id", "thread_id", "channel_id", "phone",
                                    "started_at", "about_others"}  (app.memory.jobs)
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import new_id
from app.scheduler.models import JobStatus, ScheduledJob

JobHandler = Callable[[dict[str, Any], AsyncSession], Awaitable[None]]

_HANDLERS: dict[str, JobHandler] = {}


def register_job(job_type: str, handler: JobHandler) -> None:
    if job_type in _HANDLERS and _HANDLERS[job_type] is not handler:
        raise ValueError(f"job type {job_type!r} already has a handler")
    _HANDLERS[job_type] = handler


def handler_for(job_type: str) -> JobHandler | None:
    return _HANDLERS.get(job_type)


def registered_types() -> frozenset[str]:
    return frozenset(_HANDLERS)


async def schedule_job(
    session: AsyncSession,
    *,
    job_type: str,
    payload: dict[str, Any],
    run_at: datetime,
    dedupe_key: str | None = None,
    replace: bool = False,
) -> None:
    """Stage a job in the caller's transaction. With a dedupe_key, a second schedule is a no-op
    unless `replace=True`, which moves a still-PENDING job to the new time and payload
    (debounce)."""
    stmt = insert(ScheduledJob).values(
        id=new_id(),
        type=job_type,
        payload=payload,
        run_at=run_at,
        status=JobStatus.PENDING,
        dedupe_key=dedupe_key,
    )
    if dedupe_key is None:
        await session.execute(stmt)
    elif replace:
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[ScheduledJob.dedupe_key],
                set_={
                    "run_at": run_at,
                    "payload": payload,
                    "status": JobStatus.PENDING,
                    "attempts": 0,
                },
            )
        )
    else:
        await session.execute(stmt.on_conflict_do_nothing(index_elements=[ScheduledJob.dedupe_key]))
