"""In-memory WhatsApp client for dev and tests: records every send."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.channel.whatsapp_client import (
    WA_MAX_BUTTONS,
    WA_MAX_LIST_ROWS,
    WA_TEXT_LIMIT,
    ListSection,
    count_rows,
)


@dataclass
class SentMessage:
    channel_id: str
    to: str
    kind: str  # text | buttons | list | template
    body: str
    buttons: list[tuple[str, str]] = field(default_factory=list)
    template: str | None = None
    params: list[str] = field(default_factory=list)


class FakeWhatsAppClient:
    def __init__(self) -> None:
        self.sent: list[SentMessage] = []

    async def send_text(self, channel_id: str, to: str, text: str) -> None:
        if len(text) > WA_TEXT_LIMIT:
            raise ValueError("text exceeds WhatsApp limit; split it first")
        self.sent.append(SentMessage(channel_id, to, "text", text))

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> None:
        if not 1 <= len(buttons) <= WA_MAX_BUTTONS:
            raise ValueError("WhatsApp allows 1-3 reply buttons")
        self.sent.append(SentMessage(channel_id, to, "buttons", body, list(buttons)))

    async def send_list(
        self, channel_id: str, to: str, body: str, button: str, sections: list[ListSection]
    ) -> None:
        if not 1 <= count_rows(sections) <= WA_MAX_LIST_ROWS:
            raise ValueError("WhatsApp allows 1-10 list rows")
        rows = [(r.id, r.title) for s in sections for r in s.rows]
        self.sent.append(SentMessage(channel_id, to, "list", body, rows))

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> None:
        self.sent.append(
            SentMessage(
                channel_id,
                to,
                "template",
                name,
                [(p, p) for p in buttons_payloads or []],
                template=name,
                params=list(params),
            )
        )

    def to(self, phone: str) -> list[SentMessage]:
        return [m for m in self.sent if m.to == phone]

    def drain(self) -> list[SentMessage]:
        out, self.sent = self.sent, []
        return out

    def last_buttons(self, phone: str | None = None) -> SentMessage | None:
        for m in reversed(self.sent):
            if m.kind == "buttons" and (phone is None or m.to == phone):
                return m
        return None
