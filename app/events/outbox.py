"""Transactional outbox: events are rows written in the caller's transaction."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.events.envelope import EventEnvelope
from app.events.models import OutboxEvent


def add_event(
    session: AsyncSession,
    *,
    topic: str,
    key: str,
    type: str,
    payload: dict[str, Any],
    hospital_id: uuid.UUID | None = None,
) -> EventEnvelope:
    """Stage an event in the current transaction. It is only visible once the caller commits,
    so a rolled-back state change never emits an event and a committed one never loses it."""
    envelope = EventEnvelope(type=type, hospital_id=hospital_id, payload=payload)
    session.add(
        OutboxEvent(
            id=envelope.event_id,
            topic=topic,
            key=key,
            payload=envelope.model_dump(mode="json"),
        )
    )
    return envelope
