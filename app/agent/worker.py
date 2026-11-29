"""Agent worker (PRD 9.2): consumes the inbound queue and runs each message through
`AgentRunner.handle` (thread lock, interrupt detection, resume).

Each owned partition gets one task that handles its entries one at a time, so a patient's
messages run in order. Outcomes per delivery:
- handled -> ack;
- `ThreadBusy` (another run holds the thread) -> left unacked and retried, with backoff,
  before anything newer in the partition (the queue hands a consumer its own pending
  entries first), so order holds; it never dead-letters;
- any other error -> the same retry, or dead-lettered to `inbound_dlq_stream` once it has
  been delivered `inbound_max_deliveries` times.
A worker that dies leaves its entries pending; another consumer claims them after
`inbound_claim_idle_ms`.

Run with `python -m app.agent.worker`."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Protocol

import structlog
from redis.asyncio import Redis

from app.agent.runner import ThreadBusy
from app.channel.normalize import InboundMessage
from app.channel.queue import Delivery, InboundQueue, RedisStreamQueue, default_consumer_name
from app.config import Settings, get_settings

log = structlog.get_logger(__name__)

RETRY_BASE_S = 0.5  # 0.5, 1, 2, 4 s ... before retrying a partition's head message
RETRY_MAX_S = 30.0


class Handler(Protocol):
    async def handle(self, msg: InboundMessage) -> None: ...


class InboundWorker:
    def __init__(
        self,
        queue: InboundQueue,
        runner: Handler,
        settings: Settings,
        *,
        consumer: str | None = None,
        partitions: Sequence[int] | None = None,
    ) -> None:
        self.queue = queue
        self.runner = runner
        self.consumer = consumer or default_consumer_name()
        self.partitions = list(partitions if partitions is not None else range(queue.partitions))
        self._batch = settings.worker_batch
        self._block_ms = settings.worker_block_ms
        self._max_deliveries = settings.inbound_max_deliveries

    async def process(self, delivery: Delivery) -> str:
        """Handle one delivery; returns the outcome (acked | busy | retry | dead)."""
        msg = delivery.message
        try:
            await self.runner.handle(msg)
        except ThreadBusy:
            log.info("inbound_thread_busy", thread_id=msg.thread_id, entry_id=delivery.entry_id)
            return "busy"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if delivery.deliveries >= self._max_deliveries:
                log.error(
                    "inbound_dead_lettered",
                    thread_id=msg.thread_id,
                    entry_id=delivery.entry_id,
                    deliveries=delivery.deliveries,
                    error=type(exc).__name__,
                )
                await self.queue.dead_letter(delivery, error)
                return "dead"
            log.warning(
                "inbound_handle_failed",
                thread_id=msg.thread_id,
                entry_id=delivery.entry_id,
                deliveries=delivery.deliveries,
                error=type(exc).__name__,
            )
            return "retry"
        await self.queue.ack(delivery)
        return "acked"

    async def poll_partition(self, partition: int, *, block_ms: int | None = None) -> list[str]:
        deliveries = await self.queue.consume(
            self.consumer,
            partition,
            count=self._batch,
            block_ms=self._block_ms if block_ms is None else block_ms,
        )
        outcomes = []
        for delivery in deliveries:
            outcome = await self.process(delivery)
            outcomes.append(outcome)
            if outcome in ("busy", "retry"):
                # Keep per-thread order: do not run later entries of this batch past a
                # message that still has to be retried.
                break
        return outcomes

    async def run_once(self, *, block_ms: int = 0) -> list[str]:
        """One non-blocking pass over every owned partition (tests, scripts)."""
        outcomes: list[str] = []
        for partition in self.partitions:
            outcomes += await self.poll_partition(partition, block_ms=block_ms)
        return outcomes

    async def _run_partition(self, partition: int, stop: asyncio.Event) -> None:
        failures = 0  # consecutive polls that ended on a retry: exponential backoff
        while not stop.is_set():
            try:
                outcomes = await self.poll_partition(partition)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("inbound_poll_failed", partition=partition)
                outcomes = ["retry"]
            if outcomes and outcomes[-1] in ("busy", "retry"):
                failures += 1
                await asyncio.sleep(min(RETRY_BASE_S * 2 ** (failures - 1), RETRY_MAX_S))
            else:
                failures = 0

    async def run(self, stop: asyncio.Event) -> None:
        log.info("inbound_worker_started", consumer=self.consumer, partitions=self.partitions)
        tasks = [asyncio.create_task(self._run_partition(p, stop)) for p in self.partitions]
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            log.info("inbound_worker_stopped", consumer=self.consumer)


def parse_partitions(raw: str | None, total: int) -> list[int]:
    """`WORKER_PARTITIONS=0,1` limits a process to some partitions; default is all."""
    if not raw:
        return list(range(total))
    parts = sorted({int(p) for p in raw.split(",") if p.strip()})
    if any(not 0 <= p < total for p in parts):
        raise ValueError(f"partitions must be in 0..{total - 1}")
    return parts


@asynccontextmanager
async def production_runtime(settings: Settings) -> AsyncIterator[tuple[Any, Any]]:
    """Agent runtime wired to the configured provider client (Twilio by default, Meta
    alternate); in dev without credentials, the fake client."""
    from app.agent.local import pick_embeddings, pick_models
    from app.agent.runtime import build_deps, build_runtime, postgres_checkpointer
    from app.channel.fake_client import FakeWhatsAppClient
    from app.channel.graph_client import GraphWhatsAppClient
    from app.channel.twilio_client import TwilioWhatsAppClient
    from app.db import get_session_factory
    from app.patients.service import PatientService
    from app.redis import get_redis

    sessions = get_session_factory()
    patients = PatientService(sessions)

    async def last_inbound(phone: str) -> datetime | None:
        p = await patients.get_by_phone(phone)
        return p.last_inbound_at if p else None

    wa: Any
    if settings.is_deployed and (problems := settings.channel_config_problems()):
        raise RuntimeError("worker channel configuration: " + "; ".join(problems))
    if settings.wa_provider == "twilio" and settings.twilio_auth_token.get_secret_value():
        wa = TwilioWhatsAppClient(settings, last_inbound=last_inbound)
    elif settings.wa_provider == "meta" and settings.wa_access_token.get_secret_value():
        wa = GraphWhatsAppClient(settings, last_inbound=last_inbound)
    else:
        log.warning("worker_using_fake_whatsapp_client", provider=settings.wa_provider)
        wa = FakeWhatsAppClient()
    llm, small, kind = pick_models(settings, "real" if settings.is_deployed else "auto")
    try:
        async with postgres_checkpointer(settings) as saver:
            deps = build_deps(
                settings,
                sessions,
                get_redis(),
                wa=wa,
                llm=llm,
                small_llm=small,
                embeddings=pick_embeddings(settings, kind),
            )
            yield build_runtime(deps, saver), wa
    finally:
        if isinstance(wa, GraphWhatsAppClient | TwilioWhatsAppClient):
            await wa.aclose()


async def main() -> None:
    import os

    from app.db import dispose_engine
    from app.logging import configure_logging
    from app.redis import close_redis

    configure_logging()
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    # Blocking stream reads need a connection without the shared client's 2 s socket timeout.
    stream_redis: Redis = Redis.from_url(
        settings.redis_url.get_secret_value(), decode_responses=True, socket_connect_timeout=2
    )
    try:
        async with production_runtime(settings) as (runtime, _wa):
            worker = InboundWorker(
                RedisStreamQueue(stream_redis, settings),
                runtime.runner,
                settings,
                partitions=parse_partitions(
                    os.environ.get("WORKER_PARTITIONS"), settings.inbound_partitions
                ),
            )
            await worker.run(stop)
    finally:
        await stream_redis.aclose()
        await dispose_engine()
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main())
