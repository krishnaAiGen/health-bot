"""Helpdesk side of handoff tickets: list open tickets, reply to the patient, pause the bot."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.models import HandoffStatus, HandoffTicket
from app.admin.pause import pause_bot, paused_for_s, resume_bot
from app.admin.service import audit
from app.channel.whatsapp_client import split_text

log = structlog.get_logger(__name__)

ACTIVE = (HandoffStatus.OPEN, HandoffStatus.IN_PROGRESS)
LIST_LIMIT = 200


class TicketNotFound(Exception):
    pass


class TicketClosed(Exception):
    pass


class NoThread(Exception):
    pass


class DeliveryFailed(Exception):
    pass


@dataclass(frozen=True)
class TicketView:
    id: uuid.UUID
    hospital_id: uuid.UUID | None
    patient_id: uuid.UUID | None
    thread_id: str | None
    reason: str | None
    status: HandoffStatus
    created_at: datetime
    bot_paused_for_s: int = 0


def _view(t: HandoffTicket, paused: int = 0) -> TicketView:
    return TicketView(
        t.id, t.hospital_id, t.patient_id, t.thread_id, t.reason, t.status, t.created_at, paused
    )


def split_thread(thread_id: str | None) -> tuple[str, str]:
    """thread_id is `channel_id:phone` (InboundMessage.thread_id)."""
    channel_id, sep, phone = (thread_id or "").partition(":")
    if not (sep and channel_id and phone):
        raise NoThread(thread_id)
    return channel_id, phone


class Helpdesk:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], redis: Redis, wa: Any) -> None:
        self._sessions = sessions
        self._redis = redis
        self._wa = wa

    async def get(self, ticket_id: uuid.UUID) -> TicketView:
        async with self._sessions() as s:
            t = await s.get(HandoffTicket, ticket_id)
            if t is None:
                raise TicketNotFound(ticket_id)
            return _view(t)

    async def list_tickets(
        self,
        *,
        hospital_ids: Iterable[uuid.UUID] | None,
        include_network: bool,
        statuses: Iterable[HandoffStatus] = ACTIVE,
        limit: int = LIST_LIMIT,
    ) -> list[TicketView]:
        """Oldest first (a queue). `hospital_ids=None` means every hospital."""
        q = select(HandoffTicket).where(HandoffTicket.status.in_(list(statuses)))
        if hospital_ids is not None:
            ids = list(hospital_ids)
            in_scope = HandoffTicket.hospital_id.in_(ids)
            q = q.where(
                in_scope | HandoffTicket.hospital_id.is_(None) if include_network else in_scope
            )
        elif not include_network:
            q = q.where(HandoffTicket.hospital_id.is_not(None))
        q = q.order_by(HandoffTicket.created_at, HandoffTicket.id).limit(limit)
        async with self._sessions() as s:
            rows = list(await s.scalars(q))
        out = []
        for t in rows:
            paused = await paused_for_s(self._redis, t.thread_id) if t.thread_id else 0
            out.append(_view(t, paused))
        return out

    async def reply(
        self,
        ticket_id: uuid.UUID,
        text: str,
        *,
        actor: str,
        pause_s: int,
        close: bool = False,
    ) -> TicketView:
        """Send the helpdesk agent's text to the patient and pause the bot on that thread.

        The pause is set before sending so a patient reply racing the send is not answered by
        the bot; if the send fails the pause is lifted again and nothing is recorded."""
        ticket = await self.get(ticket_id)
        if ticket.status == HandoffStatus.CLOSED:
            raise TicketClosed(ticket_id)
        channel_id, phone = split_thread(ticket.thread_id)
        thread_id = f"{channel_id}:{phone}"
        await pause_bot(self._redis, thread_id, pause_s, by=actor)
        try:
            for part in split_text(text):
                await self._wa.send_text(channel_id, phone, part)
        except Exception as exc:
            await resume_bot(self._redis, thread_id)
            log.warning("handoff_reply_failed", ticket_id=str(ticket_id), error=type(exc).__name__)
            raise DeliveryFailed(str(ticket_id)) from exc
        new_status = HandoffStatus.CLOSED if close else HandoffStatus.IN_PROGRESS
        async with self._sessions() as s:
            row = await s.get(HandoffTicket, ticket_id, with_for_update=True)
            assert row is not None
            old_status = row.status
            row.status = new_status
            audit(
                s,
                actor=actor,
                action="handoff.replied",
                entity="handoff_ticket",
                entity_id=str(ticket_id),
                # The message itself is in message_log; the audit row records the act only.
                payload={
                    "chars": len(text),
                    "from_status": str(old_status),
                    "to_status": str(new_status),
                    "bot_paused_s": pause_s,
                },
            )
            await s.commit()
            return _view(row, pause_s)
