"""Every inbound and outbound message goes to `message_log` (transcripts, 180-day retention).

Working memory in the agent is trimmed; this log is the full record the memory extractor
reads, so trimming the prompt never deletes what the patient said.

Outbound rows carry the `wamid` the Graph API returned, so delivery status callbacks
(sent / delivered / read / failed) can update them. A callback can beat the outbound insert
(Meta is fast, our commit is not); it then leaves a stub row that the insert fills in."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import cast, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel.models import MessageLog
from app.channel.whatsapp_client import ListSection
from app.db import new_id

# Status callbacks arrive out of order; a row only moves forward. `failed` is terminal.
_EMPTY = cast(literal("{}"), JSONB)
STATUS_RANK = {None: 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}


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
        stmt = insert(MessageLog).values(
            id=new_id(),
            wa_message_id=wa_message_id,
            channel_id=channel_id,
            phone=phone,
            direction=direction,
            type=type,
            body=body,
            status=status,
        )
        # Same id again: a duplicate inbound changes nothing; a status stub gets filled in.
        existing = MessageLog.__table__.c
        stmt = stmt.on_conflict_do_update(
            index_elements=[MessageLog.wa_message_id],
            set_={
                "channel_id": func.coalesce(existing.channel_id, stmt.excluded.channel_id),
                "phone": func.coalesce(existing.phone, stmt.excluded.phone),
                "direction": func.coalesce(existing.direction, stmt.excluded.direction),
                "type": func.coalesce(existing.type, stmt.excluded.type),
                # merge: a stub's status errors + the real message body
                "body": func.coalesce(existing.body, _EMPTY).op("||")(
                    func.coalesce(stmt.excluded.body, _EMPTY)
                ),
                "status": func.coalesce(existing.status, stmt.excluded.status),
            },
        )
        async with self._sessions() as s:
            await s.execute(stmt)
            await s.commit()

    async def update_status(
        self,
        *,
        wa_message_id: str,
        status: str,
        channel_id: str | None = None,
        phone: str | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Apply a delivery status callback. Returns True if the row's status changed."""
        if status not in STATUS_RANK:
            raise ValueError(f"unknown status {status!r}")
        async with self._sessions() as s:
            await s.execute(
                insert(MessageLog)
                .values(
                    id=new_id(),
                    wa_message_id=wa_message_id,
                    channel_id=channel_id,
                    phone=phone,
                    direction="outbound",
                )
                .on_conflict_do_nothing(index_elements=[MessageLog.wa_message_id])
            )
            row = await s.scalar(
                select(MessageLog)
                .where(MessageLog.wa_message_id == wa_message_id)
                .with_for_update()
            )
            assert row is not None  # inserted or already there, and we hold its row lock
            if STATUS_RANK[status] <= STATUS_RANK.get(row.status, 0):
                await s.commit()
                return False
            row.status = status
            if errors:
                row.body = {**(row.body or {}), "errors": errors}
            await s.commit()
            return True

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
    """Wraps any client and records every outbound send in `message_log`, keyed by the
    `wamid` the inner client returns (None for fakes)."""

    def __init__(self, inner: Any, logger: MessageLogger) -> None:
        self.inner = inner
        self._log = logger

    async def _record(
        self, channel_id: str, to: str, type: str, body: dict[str, Any], wamid: Any
    ) -> str | None:
        wa_message_id = wamid if isinstance(wamid, str) and wamid else None
        await self._log.log(
            channel_id=channel_id,
            phone=to,
            direction="outbound",
            type=type,
            body=body,
            wa_message_id=wa_message_id,
        )
        return wa_message_id

    async def send_text(self, channel_id: str, to: str, text: str) -> str | None:
        wamid = await self.inner.send_text(channel_id, to, text)
        return await self._record(channel_id, to, "text", {"text": text}, wamid)

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> str | None:
        wamid = await self.inner.send_buttons(channel_id, to, body, buttons)
        return await self._record(
            channel_id, to, "buttons", {"text": body, "buttons": [p for p, _ in buttons]}, wamid
        )

    async def send_list(
        self, channel_id: str, to: str, body: str, button: str, sections: list[ListSection]
    ) -> str | None:
        wamid = await self.inner.send_list(channel_id, to, body, button, sections)
        rows = [r.id for s in sections for r in s.rows]
        return await self._record(channel_id, to, "list", {"text": body, "rows": rows}, wamid)

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> str | None:
        wamid = await self.inner.send_template(channel_id, to, name, lang, params, buttons_payloads)
        return await self._record(
            channel_id, to, "template", {"template": name, "params": params}, wamid
        )
