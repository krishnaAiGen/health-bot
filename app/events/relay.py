"""Outbox dispatcher: polls unsent outbox rows and publishes them through the EventBus.

- One active dispatcher at a time (transaction-scoped advisory lock); others idle as standbys,
  so per-key order holds even with several dispatcher processes.
- A failed row blocks only later rows with the same key; other keys keep flowing.
- After MAX_ATTEMPTS failures the row is dead-lettered (`dead_at`) and stops blocking its key.
  Consumers are idempotent (`processed_events`), so redelivery is always safe."""

from __future__ import annotations

import asyncio

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import utcnow
from app.events.bus import EventBus
from app.events.envelope import EventEnvelope
from app.events.models import OutboxEvent

log = structlog.get_logger(__name__)

MAX_ATTEMPTS = 5
_DISPATCHER_LOCK_ID = 0x6F7574626F78  # "outbox"


class OutboxDispatcher:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], bus: EventBus, *, batch_size: int = 100
    ) -> None:
        self._sessions = sessions
        self._bus = bus
        self._batch = batch_size

    async def run_once(self) -> int:
        """Publish one batch in created order. Returns how many rows were marked sent."""
        sent = 0
        async with self._sessions() as session:
            got_lock = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": _DISPATCHER_LOCK_ID}
            )
            if not got_lock:
                await session.rollback()
                return 0
            rows = (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.sent_at.is_(None), OutboxEvent.dead_at.is_(None))
                    .order_by(OutboxEvent.created_at, OutboxEvent.id)
                    .limit(self._batch)
                )
            ).all()
            blocked: set[str | None] = set()
            for row in rows:
                if row.key in blocked:
                    continue
                envelope = EventEnvelope.model_validate(row.payload)
                try:
                    await self._bus.publish(row.topic or "", row.key or "", envelope)
                except Exception as exc:
                    row.attempts += 1
                    row.last_error = type(exc).__name__
                    if row.attempts >= MAX_ATTEMPTS:
                        row.dead_at = utcnow()
                        log.error("outbox_dead_lettered", event_id=str(row.id), type=envelope.type)
                    else:
                        blocked.add(row.key)
                        log.warning(
                            "outbox_publish_failed", event_id=str(row.id), attempt=row.attempts
                        )
                    continue
                row.sent_at = utcnow()
                sent += 1
            await session.commit()
        return sent

    async def run_forever(self, interval_s: float = 1.0) -> None:
        while True:
            try:
                n = await self.run_once()
            except Exception:
                log.exception("outbox_dispatch_error")
                n = 0
            if n == 0:
                await asyncio.sleep(interval_s)
