"""Inbound message queue between the webhook and the agent worker (PRD 9.1/9.2).

Kafka is deferred (docs/decisions.md); `InboundQueue` is the seam, and `RedisStreamQueue`
is the provisional implementation (docs/decisions/phase-7-channel.md):

- N streams `{inbound_stream}:{n}`, partition = crc32(phone) % N, like Kafka's key = phone.
  A worker consumes its partitions one entry at a time, so one patient's messages are
  handled in order; `thread:lock` still guards against any other writer to the thread.
- One consumer group (`inbound_group`); delivery is at-least-once. An entry is acked (and
  deleted) only after the agent handled it. A consumer gets its own unacked entries back
  before new ones; entries of a dead consumer idle longer than `inbound_claim_idle_ms` are
  claimed (XAUTOCLAIM). Redis counts deliveries; after `inbound_max_deliveries` failed
  deliveries the worker moves the entry to `inbound_dlq_stream`.
"""

from __future__ import annotations

import os
import socket
import zlib
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.channel.normalize import InboundMessage
from app.config import Settings
from app.db import utcnow

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Delivery:
    """One queued message as handed to a consumer."""

    entry_id: str
    partition: int
    message: InboundMessage
    deliveries: int  # 1 on first delivery; grows on every redelivery


class InboundQueue(Protocol):
    partitions: int

    async def publish(self, msg: InboundMessage) -> str: ...

    async def consume(
        self, consumer: str, partition: int, *, count: int, block_ms: int
    ) -> list[Delivery]: ...

    async def ack(self, delivery: Delivery) -> None: ...

    async def dead_letter(self, delivery: Delivery, error: str) -> None: ...


def partition_for(phone: str, partitions: int) -> int:
    """Stable across processes (Python's hash() is salted per process)."""
    return zlib.crc32(phone.encode()) % partitions


def default_consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


class RedisStreamQueue:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self._redis = redis
        self.partitions = settings.inbound_partitions
        self._prefix = settings.inbound_stream
        self._group = settings.inbound_group
        self._dlq = settings.inbound_dlq_stream
        self._maxlen = settings.inbound_stream_maxlen
        self._claim_idle_ms = settings.inbound_claim_idle_ms
        self._ready: set[int] = set()

    def stream(self, partition: int) -> str:
        return f"{self._prefix}:{partition}"

    @property
    def dlq_stream(self) -> str:
        return self._dlq

    async def ensure_group(self, partition: int) -> None:
        if partition in self._ready:
            return
        try:
            # id "0": entries published before the group existed are still delivered.
            await self._redis.xgroup_create(
                self.stream(partition), self._group, id="0", mkstream=True
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._ready.add(partition)

    async def publish(self, msg: InboundMessage) -> str:
        partition = partition_for(msg.phone, self.partitions)
        entry_id = await self._redis.xadd(
            self.stream(partition),
            {"msg": msg.model_dump_json()},
            maxlen=self._maxlen,
            approximate=True,
        )
        return _s(entry_id)

    async def consume(
        self, consumer: str, partition: int, *, count: int, block_ms: int
    ) -> list[Delivery]:
        """In order of preference, so a partition never runs past an unfinished message:
        1. this consumer's own unacked entries (a failed or busy message is retried first);
        2. entries of other consumers idle for `inbound_claim_idle_ms` (a crashed worker);
        3. new entries (blocking up to `block_ms`)."""
        await self.ensure_group(partition)
        stream = self.stream(partition)
        own = await self._redis.xreadgroup(self._group, consumer, {stream: "0"}, count=count)
        out = await self._decode_all(partition, _entries(own), redelivered=True)
        if out:
            return out
        claimed = await self._redis.xautoclaim(
            stream, self._group, consumer, min_idle_time=self._claim_idle_ms, count=count
        )
        out = await self._decode_all(partition, claimed[1] if claimed else [], redelivered=True)
        if out:
            return out
        new = await self._redis.xreadgroup(
            self._group, consumer, {stream: ">"}, count=count, block=block_ms or None
        )
        return await self._decode_all(partition, _entries(new), redelivered=False)

    async def _decode_all(
        self, partition: int, entries: list[Any], *, redelivered: bool
    ) -> list[Delivery]:
        stream = self.stream(partition)
        out: list[Delivery] = []
        for entry_id, fields in entries:
            eid = _s(entry_id)
            deliveries = 1
            if redelivered:
                info = await self._redis.xpending_range(stream, self._group, eid, eid, 1)
                deliveries = int(info[0]["times_delivered"]) if info else 1
            delivery = await self._decode(partition, eid, fields, deliveries=deliveries)
            if delivery is not None:
                out.append(delivery)
        return out

    async def _decode(
        self, partition: int, entry_id: str, fields: dict[Any, Any] | None, *, deliveries: int
    ) -> Delivery | None:
        raw = (fields or {}).get("msg") or (fields or {}).get(b"msg")
        try:
            msg = InboundMessage.model_validate_json(_s(raw))
        except Exception:
            # Unparseable (or trimmed away): park it in the DLQ rather than loop on it.
            log.error("inbound_entry_undecodable", entry_id=entry_id, partition=partition)
            await self._redis.xadd(
                self._dlq,
                {"stream": self.stream(partition), "entry_id": entry_id, "error": "undecodable"},
            )
            await self._redis.xack(self.stream(partition), self._group, entry_id)
            return None
        return Delivery(entry_id, partition, msg, deliveries)

    async def ack(self, delivery: Delivery) -> None:
        stream = self.stream(delivery.partition)
        await self._redis.xack(stream, self._group, delivery.entry_id)
        await self._redis.xdel(stream, delivery.entry_id)

    async def dead_letter(self, delivery: Delivery, error: str) -> None:
        await self._redis.xadd(
            self._dlq,
            {
                "msg": delivery.message.model_dump_json(),
                "stream": self.stream(delivery.partition),
                "entry_id": delivery.entry_id,
                "deliveries": str(delivery.deliveries),
                "error": error[:500],
                "dead_at": utcnow().isoformat(),
            },
            maxlen=self._maxlen,
            approximate=True,
        )
        await self.ack(delivery)


def _entries(resp: Any) -> list[Any]:
    """XREADGROUP reply -> [(entry_id, fields), ...]."""
    return [e for _stream, entries in resp or [] for e in entries]


def _s(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
