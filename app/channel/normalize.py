"""Normalized inbound WhatsApp message (PRD 9.1). The webhook (phase 7) produces these."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.db import utcnow


class InboundMessage(BaseModel):
    message_id: str
    channel_id: str
    phone: str
    type: Literal["text", "button", "list_reply", "unsupported"] = "text"
    text: str | None = None
    payload: str | None = None
    timestamp: datetime = Field(default_factory=utcnow)

    @property
    def thread_id(self) -> str:
        return f"{self.channel_id}:{self.phone}"

    @property
    def display_text(self) -> str:
        """What the patient 'said', for the transcript: typed text or the button they tapped."""
        if self.text:
            return self.text
        if self.payload:
            return f"[tapped {self.payload.split(':', 1)[0].lower()}]"
        return ""
