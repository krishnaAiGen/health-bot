"""Writes awaiting patient confirmation (`pending_actions`), created by the agent's confirm step.

The pending action id is the write's `action_id`, so a replayed confirmation never runs the
write twice."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.models import PendingAction, PendingActionStatus
from app.db import new_id, utcnow


@dataclass(frozen=True)
class PendingView:
    id: uuid.UUID
    thread_id: str
    patient_id: uuid.UUID
    tool_name: str
    args: dict[str, Any]
    lock_token: str | None
    status: PendingActionStatus
    expires_at: datetime

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or utcnow()) >= self.expires_at


def _view(a: PendingAction) -> PendingView:
    assert a.thread_id and a.patient_id and a.tool_name and a.expires_at
    return PendingView(
        id=a.id,
        thread_id=a.thread_id,
        patient_id=a.patient_id,
        tool_name=a.tool_name,
        args=dict(a.args or {}),
        lock_token=a.lock_token,
        status=a.status,
        expires_at=a.expires_at,
    )


class PendingActions:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def create(
        self,
        *,
        thread_id: str,
        patient_id: uuid.UUID,
        tool_name: str,
        args: dict[str, Any],
        lock_token: str | None,
        ttl_s: int,
    ) -> PendingView:
        async with self._sessions() as s:
            row = PendingAction(
                id=new_id(),
                thread_id=thread_id,
                patient_id=patient_id,
                tool_name=tool_name,
                args=args,
                lock_token=lock_token,
                status=PendingActionStatus.PENDING,
                expires_at=utcnow() + timedelta(seconds=ttl_s),
            )
            s.add(row)
            await s.commit()
            return _view(row)

    async def get(self, action_id: uuid.UUID) -> PendingView | None:
        async with self._sessions() as s:
            row = await s.get(PendingAction, action_id)
            return _view(row) if row else None

    async def resolve(self, action_id: uuid.UUID, status: PendingActionStatus) -> bool:
        """Move PENDING -> status. False if it was already resolved (claim semantics)."""
        async with self._sessions() as s:
            claimed = await s.scalar(
                update(PendingAction)
                .where(
                    PendingAction.id == action_id,
                    PendingAction.status == PendingActionStatus.PENDING,
                )
                .values(status=status)
                .returning(PendingAction.id)
            )
            await s.commit()
            return claimed is not None
