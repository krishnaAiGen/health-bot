"""Event envelope (PRD 7.6) and topic / type names."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.db import new_id, utcnow

APPOINTMENT_EVENTS = "appointment-events"
WAITLIST_EVENTS = "waitlist-events"
CONVERSATION_EVENTS = "conversation-events"

APPOINTMENT_BOOKED = "appointment.booked"
APPOINTMENT_CANCELLED = "appointment.cancelled"
APPOINTMENT_RESCHEDULED = "appointment.rescheduled"
SLOT_FREED = "slot.freed"
CONVERSATION_ENDED = "conversation.ended"


class EventEnvelope(BaseModel):
    event_id: uuid.UUID = Field(default_factory=new_id)
    type: str
    occurred_at: datetime = Field(default_factory=utcnow)
    hospital_id: uuid.UUID | None = None
    payload: dict[str, Any]
    version: int = 1
