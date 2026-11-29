"""SchedulerWorker (PRD 7.3): SKIP LOCKED claiming under two concurrent workers, handler writes
committed with DONE, retries with exponential backoff, FAILED after 5, unknown types."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import new_id, utcnow
from app.events.models import OutboxEvent
from app.events.outbox import add_event
from app.scheduler.jobs import register_job, schedule_job
from app.scheduler.models import JobStatus, ScheduledJob
from app.scheduler.worker import SchedulerWorker, backoff
from tests.phase5_helpers import Clock, isolated_job_registry  # noqa: F401


async def _stage(
    sessions: async_sessionmaker[AsyncSession],
    job_type: str,
    n: int = 1,
    *,
    delay: timedelta = timedelta(seconds=-1),
) -> list[uuid.UUID]:
    async with sessions() as s:
        for i in range(n):
            await schedule_job(
                s,
                job_type=job_type,
                payload={"i": i},
                run_at=utcnow() + delay,
                dedupe_key=f"{job_type}:{i}:{new_id()}",
            )
        await s.commit()
        rows = await s.scalars(select(ScheduledJob.id).where(ScheduledJob.type == job_type))
        return list(rows)


async def _jobs(sessions: async_sessionmaker[AsyncSession]) -> dict[uuid.UUID, ScheduledJob]:
    async with sessions() as s:
        return {j.id: j for j in await s.scalars(select(ScheduledJob))}


async def _outbox_count(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as s:
        return int(await s.scalar(select(func.count()).select_from(OutboxEvent)) or 0)


async def test_two_concurrent_workers_run_each_job_exactly_once(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seen: list[int] = []

    async def handler(payload: dict[str, Any], session: AsyncSession) -> None:
        seen.append(payload["i"])
        add_event(session, topic="t", key="k", type="test.ran", payload=payload)
        await asyncio.sleep(0.005)  # let the other worker interleave

    register_job("test.count", handler)
    await _stage(sessions, "test.count", 40)
    a = SchedulerWorker(sessions, batch_size=100)
    b = SchedulerWorker(sessions, batch_size=100)
    out_a, out_b = await asyncio.gather(a.run_once(), b.run_once())

    assert sorted(seen) == list(range(40))  # each handler ran once
    assert out_a and out_b  # both workers took a share
    assert {o.job_id for o in out_a}.isdisjoint({o.job_id for o in out_b})
    assert all(j.status == JobStatus.DONE for j in (await _jobs(sessions)).values())
    assert await _outbox_count(sessions) == 40  # handler writes committed with DONE


async def test_failure_rolls_back_handler_writes_and_backs_off(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    calls = 0

    async def handler(payload: dict[str, Any], session: AsyncSession) -> None:
        nonlocal calls
        calls += 1
        add_event(session, topic="t", key="k", type="test.partial", payload={})
        await session.flush()
        raise RuntimeError("boom")

    register_job("test.fail", handler)
    [job_id] = await _stage(sessions, "test.fail")
    clock = Clock()
    worker = SchedulerWorker(sessions, clock=clock, backoff_base_s=30, max_attempts=5)

    delays = []
    for attempt in range(1, 5):
        [outcome] = await worker.run_once()
        assert outcome.status == JobStatus.PENDING and outcome.attempts == attempt
        job = (await _jobs(sessions))[job_id]
        assert job.attempts == attempt and job.status == JobStatus.PENDING
        assert job.run_at is not None
        delays.append(job.run_at - clock.now)
        assert await worker.run_once() == []  # not due until the backoff passes
        clock.now = job.run_at

    assert delays == [timedelta(seconds=s) for s in (30, 60, 120, 240)]
    [outcome] = await worker.run_once()
    assert outcome.status == JobStatus.FAILED and outcome.attempts == 5
    job = (await _jobs(sessions))[job_id]
    assert job.status == JobStatus.FAILED and job.attempts == 5
    assert calls == 5
    assert await _outbox_count(sessions) == 0  # every attempt's writes rolled back
    clock.advance(days=1)
    assert await worker.run_once() == []  # FAILED is terminal


async def test_retry_then_success(sessions: async_sessionmaker[AsyncSession]) -> None:
    attempts = 0

    async def flaky(payload: dict[str, Any], session: AsyncSession) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("transient")

    register_job("test.flaky", flaky)
    [job_id] = await _stage(sessions, "test.flaky")
    clock = Clock()
    worker = SchedulerWorker(sessions, clock=clock)
    for _ in range(3):
        await worker.run_once()
        clock.advance(hours=1)
    job = (await _jobs(sessions))[job_id]
    assert job.status == JobStatus.DONE and job.attempts == 2


async def test_unknown_job_type_fails_immediately(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    [job_id] = await _stage(sessions, "nobody.handles.this")
    [outcome] = await SchedulerWorker(sessions).run_once()
    assert outcome.status == JobStatus.FAILED
    job = (await _jobs(sessions))[job_id]
    assert job.status == JobStatus.FAILED and job.attempts == 1


async def test_only_due_pending_jobs_run_in_run_at_order(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    order: list[int] = []

    async def handler(payload: dict[str, Any], session: AsyncSession) -> None:
        order.append(payload["i"])

    register_job("test.order", handler)
    now = utcnow()
    async with sessions() as s:
        for i, offset in ((0, -10), (1, -30), (2, -20), (3, 3600)):
            await schedule_job(
                s,
                job_type="test.order",
                payload={"i": i},
                run_at=now + timedelta(seconds=offset),
                dedupe_key=f"order:{i}",
            )
        await schedule_job(
            s,
            job_type="test.order",
            payload={"i": 9},
            run_at=now - timedelta(minutes=5),
            dedupe_key="order:cancelled",
        )
        await s.commit()
    async with sessions() as s:
        job = await s.scalar(
            select(ScheduledJob).where(ScheduledJob.dedupe_key == "order:cancelled")
        )
        assert job is not None
        job.status = JobStatus.CANCELLED
        await s.commit()

    await SchedulerWorker(sessions).run_once()
    assert order == [1, 2, 0]  # oldest run_at first; future and CANCELLED untouched


async def test_batch_size_caps_one_poll(sessions: async_sessionmaker[AsyncSession]) -> None:
    async def handler(payload: dict[str, Any], session: AsyncSession) -> None:
        return None

    register_job("test.batch", handler)
    await _stage(sessions, "test.batch", 5)
    worker = SchedulerWorker(sessions, batch_size=2)
    assert len(await worker.run_once()) == 2
    assert len(await worker.run_once()) == 2
    assert len(await worker.run_once()) == 1


async def test_run_forever_polls_and_survives_errors(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: Any
) -> None:
    worker = SchedulerWorker(sessions, batch_size=10)
    calls = 0

    async def fake_run_once() -> list[Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("db hiccup")
        if calls >= 3:
            raise asyncio.CancelledError
        return []

    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(worker, "run_once", fake_run_once)
    monkeypatch.setattr("app.scheduler.worker.asyncio.sleep", fake_sleep)
    try:
        await worker.run_forever(7.0)
    except asyncio.CancelledError:
        pass
    assert calls == 3 and sleeps == [7.0, 7.0]


def test_backoff_is_exponential_and_capped() -> None:
    assert [backoff(n, 30, 3600).total_seconds() for n in range(1, 9)] == [
        30,
        60,
        120,
        240,
        480,
        960,
        1920,
        3600,
    ]
