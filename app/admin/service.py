"""Handoff tickets and audit rows."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.models import AuditLog, HandoffTicket
from app.db import new_id


def audit(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    entity: str,
    entity_id: str | None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Stage an audit row in the caller's transaction."""
    session.add(
        AuditLog(
            id=new_id(),
            actor=actor,
            action=action,
            entity=entity,
            entity_id=entity_id,
            payload=payload,
        )
    )


class HandoffService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def open_ticket(
        self,
        *,
        hospital_id: uuid.UUID | None,
        patient_id: uuid.UUID | None,
        thread_id: str,
        reason: str,
    ) -> uuid.UUID:
        async with self._sessions() as s:
            ticket = HandoffTicket(
                id=new_id(),
                hospital_id=hospital_id,
                patient_id=patient_id,
                thread_id=thread_id,
                reason=reason[:500],
            )
            s.add(ticket)
            audit(
                s,
                actor=f"patient:{patient_id}" if patient_id else "system",
                action="handoff.opened",
                entity="handoff_ticket",
                entity_id=str(ticket.id),
                payload={"reason": reason[:500]},
            )
            await s.commit()
            return ticket.id
