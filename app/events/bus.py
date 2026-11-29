"""Event bus interface and the v1 in-process implementation (Kafka deferred, docs/decisions.md).

Consumers register per topic with a stable name. `InProcessEventBus.publish` runs every consumer
of the topic through `run_once`, so a redelivered event is applied at most once per consumer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events.envelope import EventEnvelope
from app.events.idempotency import run_once

log = structlog.get_logger(__name__)

Handler = Callable[[EventEnvelope, AsyncSession], Awaitable[None]]


class EventBus(Protocol):
    async def publish(self, topic: str, key: str, envelope: EventEnvelope) -> None: ...


@dataclass
class _Subscription:
    consumer: str
    handler: Handler
    types: frozenset[str] | None


@dataclass
class InProcessEventBus:
    sessions: async_sessionmaker[AsyncSession]
    _subs: dict[str, list[_Subscription]] = field(default_factory=dict)

    def subscribe(
        self, topic: str, consumer: str, handler: Handler, *, types: set[str] | None = None
    ) -> None:
        subs = self._subs.setdefault(topic, [])
        if any(s.consumer == consumer for s in subs):
            raise ValueError(f"consumer {consumer!r} already subscribed to {topic!r}")
        subs.append(_Subscription(consumer, handler, frozenset(types) if types else None))

    async def publish(self, topic: str, key: str, envelope: EventEnvelope) -> None:
        """Deliver to every consumer; raise if any failed so the outbox row is retried.

        Consumers that already succeeded are skipped on redelivery by `processed_events`."""
        failures: list[str] = []
        for sub in self._subs.get(topic, []):
            if sub.types is not None and envelope.type not in sub.types:
                continue
            try:
                await run_once(self.sessions, envelope, sub.consumer, sub.handler)
            except Exception:
                log.exception("event_consumer_failed", consumer=sub.consumer, type=envelope.type)
                failures.append(sub.consumer)
        if failures:
            raise ConsumerFailed(failures)


class ConsumerFailed(Exception):
    def __init__(self, consumers: list[str]) -> None:
        super().__init__(f"consumers failed: {', '.join(consumers)}")
        self.consumers = consumers
