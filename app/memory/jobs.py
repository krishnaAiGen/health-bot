"""Scheduled-job handler that turns the debounced conversation job into an event.

The scheduler worker (phase 5) calls `emit_conversation_ended` when the job is due; the event
is written to the outbox in the scheduler's transaction."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.envelope import CONVERSATION_ENDED, CONVERSATION_EVENTS, EventEnvelope
from app.events.outbox import add_event


def emit_conversation_ended(session: AsyncSession, payload: dict[str, Any]) -> EventEnvelope:
    return add_event(
        session,
        topic=CONVERSATION_EVENTS,
        key=str(payload["patient_id"]),
        type=CONVERSATION_ENDED,
        payload=payload,
    )


async def conversation_ended_job(payload: dict[str, Any], session: AsyncSession) -> None:
    emit_conversation_ended(session, payload)
