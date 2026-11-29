"""WhatsApp 24-hour customer-service window (PRD 7.3, 9.3).

Free-form messages (text, reply buttons) may only be sent within 24 h of the patient's last
inbound message (`patients.last_inbound_at`); outside it Meta only accepts approved templates.
`SessionWindowClient` wraps any `WhatsAppClient` and raises `OutsideSessionWindow` instead of
sending a session message out of window. Templates always go through."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from app.channel.whatsapp_client import WhatsAppClient
from app.db import utcnow
from app.patients.service import PatientService

SESSION_WINDOW = timedelta(hours=24)

LastInbound = Callable[[str], Awaitable[datetime | None]]


class OutsideSessionWindow(Exception):
    """A free-form message was attempted more than 24 h after the patient's last message."""

    def __init__(self, to: str, last_inbound_at: datetime | None) -> None:
        super().__init__("outside the 24h WhatsApp session window; use a template")
        self.to = to
        self.last_inbound_at = last_inbound_at


def within_window(
    last_inbound_at: datetime | None, now: datetime, window: timedelta = SESSION_WINDOW
) -> bool:
    return last_inbound_at is not None and now - last_inbound_at < window


def last_inbound_from(patients: PatientService) -> LastInbound:
    async def lookup(phone: str) -> datetime | None:
        patient = await patients.get_by_phone(phone)
        return patient.last_inbound_at if patient else None

    return lookup


class SessionWindowClient:
    """Enforces the window on `send_text` / `send_buttons`; `send_template` is unrestricted."""

    def __init__(
        self,
        inner: WhatsAppClient | Any,
        last_inbound: LastInbound,
        *,
        clock: Callable[[], datetime] = utcnow,
        window: timedelta = SESSION_WINDOW,
    ) -> None:
        self.inner = inner
        self._last_inbound = last_inbound
        self._clock = clock
        self._window = window

    async def ensure_open(self, to: str) -> None:
        last = await self._last_inbound(to)
        if not within_window(last, self._clock(), self._window):
            raise OutsideSessionWindow(to, last)

    async def send_text(self, channel_id: str, to: str, text: str) -> None:
        await self.ensure_open(to)
        await self.inner.send_text(channel_id, to, text)

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> None:
        await self.ensure_open(to)
        await self.inner.send_buttons(channel_id, to, body, buttons)

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> None:
        await self.inner.send_template(channel_id, to, name, lang, params, buttons_payloads)
