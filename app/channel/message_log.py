"""Every inbound and outbound message goes to `message_log` (transcripts, 180-day retention).

Working memory in the agent is trimmed; this log is the full record the memory extractor
reads, so trimming the prompt never deletes what the patient said."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel.models import MessageLog
from app.db import new_id


class MessageLogger:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def log(
        self,
        *,
        channel_id: str,
        phone: str,
        direction: str,
        type: str,
        body: dict[str, Any],
        wa_message_id: str | None = None,
        status: str | None = None,
    ) -> None:
        async with self._sessions() as s:
            await s.execute(
                insert(MessageLog)
                .values(
                    id=new_id(),
                    wa_message_id=wa_message_id,
                    channel_id=channel_id,
                    phone=phone,
                    direction=direction,
                    type=type,
                    body=body,
                    status=status,
                )
                .on_conflict_do_nothing(index_elements=[MessageLog.wa_message_id])
            )
            await s.commit()

    async def transcript(
        self, channel_id: str, phone: str, since: datetime, until: datetime
    ) -> list[tuple[str, str]]:
        """(direction, text) pairs in order, for the memory extractor."""
        async with self._sessions() as s:
            rows = await s.scalars(
                select(MessageLog)
                .where(
                    MessageLog.channel_id == channel_id,
                    MessageLog.phone == phone,
                    MessageLog.created_at >= since,
                    MessageLog.created_at <= until,
                )
                .order_by(MessageLog.created_at, MessageLog.id)
            )
            out = []
            for r in rows:
                text = (r.body or {}).get("text")
                if isinstance(text, str) and text:
                    out.append((r.direction or "", text))
            return out


class LoggingWhatsAppClient:
    """Wraps any client and records every outbound send in `message_log`."""

    def __init__(self, inner: Any, logger: MessageLogger) -> None:
        self.inner = inner
        self._log = logger

    async def send_text(self, channel_id: str, to: str, text: str) -> None:
        await self.inner.send_text(channel_id, to, text)
        await self._log.log(
            channel_id=channel_id, phone=to, direction="outbound", type="text", body={"text": text}
        )

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> None:
        await self.inner.send_buttons(channel_id, to, body, buttons)
        await self._log.log(
            channel_id=channel_id,
            phone=to,
            direction="outbound",
            type="buttons",
            body={"text": body, "buttons": [p for p, _ in buttons]},
        )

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
        await self._log.log(
            channel_id=channel_id,
            phone=to,
            direction="outbound",
            type="template",
            body={"template": name, "params": params},
        )
