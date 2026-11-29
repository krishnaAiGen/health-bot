"""Background worker processes: `python -m app.workers scheduler|dispatcher|domain`.

- scheduler:  polls `scheduled_jobs` (reminders, follow-ups, reconcile / reschedule retries,
              conversation end, waitlist offer expiry) through `SchedulerWorker`.
- dispatcher: `OutboxDispatcher.run_forever` publishing through the event bus.
- domain:     the event-bus consumers (notifications + memory + waitlist). With the v1
              in-process bus a consumer runs inside the publisher, so this role runs the
              dispatcher loop with
              every consumer subscribed; `dispatcher` does the same. Only one dispatcher is
              active at a time (advisory lock), so running both is safe. When a broker lands,
              `dispatcher` publishes to it and `domain` consumes from it
              (docs/decisions/phase-5-notifications.md)."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.service import AppointmentService
from app.channel.message_log import LoggingWhatsAppClient, MessageLogger
from app.config import Settings, get_settings
from app.db import dispose_engine, get_session_factory, utcnow
from app.events.bus import InProcessEventBus
from app.events.relay import OutboxDispatcher
from app.hospitals.service import Directory
from app.integrations.registry import AdapterRegistry
from app.logging import configure_logging
from app.memory import consumers as memory_consumers
from app.memory.service import MemoryService
from app.notifications import consumer as notification_consumer
from app.notifications.service import NotificationService
from app.notifications.session_window import SessionWindowClient, last_inbound_from
from app.patients.service import PatientService
from app.redis import close_redis, get_redis
from app.scheduler.registry import register_all
from app.scheduler.worker import SchedulerWorker
from app.waitlist import consumer as waitlist_consumer
from app.waitlist.service import WaitlistService

log = structlog.get_logger(__name__)

ROLES = ("scheduler", "dispatcher", "domain", "sync")


@dataclass
class WorkerContext:
    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    patients: PatientService
    directory: Directory
    appointments: AppointmentService
    memory: MemoryService
    message_log: MessageLogger
    wa: SessionWindowClient
    notifications: NotificationService
    waitlist: WaitlistService | None = None  # phase 6


def make_whatsapp_client(settings: Settings, patients: PatientService | None = None) -> Any:
    """The configured provider client (Twilio / Meta); the fake only outside deployed envs."""
    from app.channel.factory import make_whatsapp_client as factory

    last_inbound = None
    if patients is not None:

        async def last_inbound(phone: str) -> datetime | None:
            p = await patients.get_by_phone(phone)
            return p.last_inbound_at if p else None

    return factory(settings, last_inbound=last_inbound)


def build_context(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    *,
    wa: Any,
    embeddings: Any = None,
    adapters: AdapterRegistry | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> WorkerContext:
    from app.memory.embeddings import HashEmbeddings

    patients = PatientService(sessions)
    directory = Directory(sessions)
    message_log = MessageLogger(sessions)
    appointments = AppointmentService(
        sessions,
        redis,
        adapters or AdapterRegistry(sessions),
        directory=directory,
        patients=patients,
        hold_ttl_s=settings.slot_hold_ttl_s,
    )
    memory = MemoryService(
        sessions,
        embeddings if embeddings is not None else HashEmbeddings(),
        patients=patients,
        directory=directory,
    )
    window = SessionWindowClient(
        LoggingWhatsAppClient(wa, message_log), last_inbound_from(patients), clock=clock
    )
    notifications = NotificationService(
        sessions,
        window,
        appointments,
        patients=patients,
        directory=directory,
        memory=memory,
        default_lead_hours=settings.reminder_lead_hours_default,
        follow_up_window_days=settings.follow_up_window_days,
        follow_up_scan_hour_utc=settings.follow_up_scan_hour_utc,
        clock=clock,
    )
    waitlist = WaitlistService(
        sessions,
        redis,
        appointments,
        window,
        patients=patients,
        directory=directory,
        memory=memory,
        offer_ttl_s=settings.offer_hold_ttl_s,
        clock=clock,
    )
    return WorkerContext(
        settings=settings,
        sessions=sessions,
        redis=redis,
        patients=patients,
        directory=directory,
        appointments=appointments,
        memory=memory,
        message_log=message_log,
        wa=window,
        notifications=notifications,
        waitlist=waitlist,
    )


def register_jobs(ctx: WorkerContext) -> None:
    """Every job type the scheduler runs: earlier phases' plus the notification jobs."""
    register_all(ctx.appointments)
    notification_consumer.register_jobs(ctx.notifications)
    if ctx.waitlist is not None:
        waitlist_consumer.register_jobs(ctx.waitlist)


def build_scheduler(
    ctx: WorkerContext, *, clock: Callable[[], datetime] = utcnow
) -> SchedulerWorker:
    s = ctx.settings
    return SchedulerWorker(
        ctx.sessions,
        batch_size=s.scheduler_batch_size,
        max_attempts=s.scheduler_max_attempts,
        backoff_base_s=s.scheduler_backoff_base_s,
        backoff_max_s=s.scheduler_backoff_max_s,
        clock=clock,
    )


def build_bus(ctx: WorkerContext, small_llm: Any) -> InProcessEventBus:
    bus = InProcessEventBus(ctx.sessions)
    notification_consumer.register(bus, ctx.notifications)
    memory_consumers.register(bus, ctx.memory, small_llm, ctx.message_log, ctx.appointments)
    return bus


def register_waitlist(bus: InProcessEventBus, ctx: WorkerContext) -> None:
    """Phase 6: the waitlist consumer on appointment-events (slot.freed, cancelled,
    rescheduled). Kept out of `build_bus` so its subscriber list stays as phase 5 pinned it;
    the integrator may fold it in."""
    if ctx.waitlist is not None:
        waitlist_consumer.register(bus, ctx.waitlist)


async def seed_recurring_jobs(ctx: WorkerContext) -> None:
    async with ctx.sessions() as session:
        await ctx.notifications.ensure_follow_up_scan(session)
        await session.commit()


async def run(role: str, settings: Settings | None = None) -> None:
    from app.agent.local import pick_embeddings, pick_models

    settings = settings or get_settings()
    _, small_llm, kind = pick_models(settings)
    sessions = get_session_factory()
    adapters = AdapterRegistry(sessions)  # one registry (and breaker per hospital) per process
    ctx = build_context(
        settings,
        sessions,
        get_redis(),
        wa=make_whatsapp_client(settings, PatientService(sessions)),
        embeddings=pick_embeddings(settings, kind),
        adapters=adapters,
    )
    log.info("worker_starting", role=role)
    try:
        if role == "sync":
            # PRD 7.4: slots every 5 min for 14 days, doctor list nightly.
            from app.integrations.sync_worker import run_sync_forever

            await run_sync_forever(ctx.sessions, ctx.redis, adapters)
        elif role == "scheduler":
            register_jobs(ctx)
            await seed_recurring_jobs(ctx)
            await build_scheduler(ctx).run_forever(settings.scheduler_poll_interval_s)
        else:
            bus = build_bus(ctx, small_llm)
            register_waitlist(bus, ctx)
            dispatcher = OutboxDispatcher(ctx.sessions, bus)
            await dispatcher.run_forever(settings.dispatcher_poll_interval_s)
    finally:
        await dispose_engine()
        await close_redis()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.workers")
    parser.add_argument("role", choices=ROLES)
    args = parser.parse_args(argv)
    configure_logging()
    try:
        asyncio.run(run(args.role))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
