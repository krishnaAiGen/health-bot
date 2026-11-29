"""Outbound WhatsApp client interface (PRD 9.3). Providers: `twilio_client.py` (default) and
`graph_client.py` (Meta Cloud API, alternate).

Send methods return the provider message id (Twilio MessageSid or Meta wamid) when there is
one, so `LoggingWhatsAppClient` can key `message_log` rows by it for status callbacks.
Fakes may return None."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

WA_TEXT_LIMIT = 4096
WA_MAX_BUTTONS = 3
WA_MAX_LIST_ROWS = 10
WA_BUTTON_TITLE_LIMIT = 20
WA_LIST_ROW_TITLE_LIMIT = 24
WA_LIST_ROW_DESCRIPTION_LIMIT = 72
WA_INTERACTIVE_BODY_LIMIT = 1024

# phone -> when the patient last wrote to us (24 h session window check)
LastInbound = Callable[[str], Awaitable[datetime | None]]


class WhatsAppError(Exception):
    """Base for outbound failures. Messages never contain the access token."""


class OutsideSessionWindow(WhatsAppError):
    """Free-form messages need an inbound from the patient within 24 h; use a template."""


class WhatsAppSendError(WhatsAppError):
    def __init__(self, status: int, code: int | None = None, title: str | None = None) -> None:
        self.status, self.code, self.title = status, code, title
        super().__init__(f"WhatsApp send failed: HTTP {status} code={code} {title or ''}".strip())


@dataclass(frozen=True)
class ListRow:
    id: str  # payload returned in the list_reply
    title: str
    description: str | None = None


@dataclass(frozen=True)
class ListSection:
    title: str
    rows: list[ListRow] = field(default_factory=list)


class WhatsAppClient(Protocol):
    async def send_text(self, channel_id: str, to: str, text: str) -> str | None: ...

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> str | None:
        """buttons: (payload, title) pairs, at most 3."""
        ...

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> str | None: ...


class ListWhatsAppClient(WhatsAppClient, Protocol):
    """Clients that can also send list pickers (PRD 9.3 `send_list`, at most 10 rows).
    Kept out of the base protocol so existing fakes and wrappers stay valid."""

    async def send_list(
        self, channel_id: str, to: str, body: str, button: str, sections: list[ListSection]
    ) -> str | None: ...


def count_rows(sections: list[ListSection]) -> int:
    return sum(len(s.rows) for s in sections)


def split_text(text: str, limit: int = WA_TEXT_LIMIT) -> list[str]:
    """Split on paragraph/line/space boundaries so no chunk exceeds WhatsApp's limit."""
    chunks: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = max(
            rest.rfind("\n\n", 0, limit), rest.rfind("\n", 0, limit), rest.rfind(" ", 0, limit)
        )
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks
