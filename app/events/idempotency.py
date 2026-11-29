"""Exactly-once effects for at-least-once delivery, via `processed_events (event_id, consumer)`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events.envelope import EventEnvelope
from app.events.models import ProcessedEvent


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    envelope: EventEnvelope,
    consumer: str,
    handler: Callable[[EventEnvelope, AsyncSession], Awaitable[None]],
) -> bool:
    """Run `handler` unless this consumer already processed the event. Returns True if it ran.

    The marker row and the handler's DB writes commit in one transaction: if the handler raises,
    both roll back and the event is retried. A concurrent duplicate blocks on the marker's
    primary key and then sees it as already processed."""
    async with sessions() as session:
        inserted = await session.scalar(
            insert(ProcessedEvent)
            .values(event_id=envelope.event_id, consumer=consumer)
            .on_conflict_do_nothing()
            .returning(ProcessedEvent.event_id)
        )
        if inserted is None:
            await session.rollback()
            return False
        await handler(envelope, session)
        await session.commit()
        return True
