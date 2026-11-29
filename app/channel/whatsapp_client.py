"""Outbound WhatsApp client interface (PRD 9.3). The Graph API client lands in phase 7."""

from __future__ import annotations

from typing import Protocol

WA_TEXT_LIMIT = 4096
WA_MAX_BUTTONS = 3


class WhatsAppClient(Protocol):
    async def send_text(self, channel_id: str, to: str, text: str) -> None: ...

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> None:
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
    ) -> None: ...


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
