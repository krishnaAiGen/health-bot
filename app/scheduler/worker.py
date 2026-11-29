"""Scheduler worker (PRD 7.3): runs due `scheduled_jobs` rows through their registered handler.

Each job is claimed in its own transaction with
`SELECT … WHERE status='PENDING' AND run_at <= now() ORDER BY run_at LIMIT 1 FOR UPDATE SKIP
LOCKED`; a poll claims up to `batch_size` jobs this way (docs/decisions/phase-5-notifications.md).
The handler runs inside that transaction (in a savepoint), so its writes and the DONE status
commit together, and a second worker never sees a row the first one holds.

On an exception the savepoint is rolled back, `attempts` goes up and `run_at` is pushed back
exponentially; after `max_attempts` the job is FAILED. An unknown job type is FAILED at once.
Handlers must not commit or roll back the session themselves."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import utcnow
from app.scheduler.jobs import JobHandler, handler_for, max_attempts_for, on_failed_for
from app.scheduler.models import JobStatus, ScheduledJob

log = structlog.get_logger(__name__)


def backoff(attempts: int, base_s: int, max_s: int) -> timedelta:
    """Delay before retry number `attempts` (1-based): base, 2·base, 4·base … capped."""
    return timedelta(seconds=min(max_s, base_s * 2 ** max(0, attempts - 1)))


@dataclass(frozen=True)
class JobOutcome:
    job_id: uuid.UUID
    type: str | None
    status: JobStatus  # DONE, FAILED, or PENDING (scheduled for a retry)
    attempts: int


class SchedulerWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        batch_size: int = 100,
        max_attempts: int = 5,
        backoff_base_s: int = 30,
        backoff_max_s: int = 3600,
        clock: Callable[[], datetime] = utcnow,
        resolve: Callable[[str], JobHandler | None] = handler_for,
    ) -> None:
        self._sessions = sessions
        self._batch = batch_size
        self._max_attempts = max_attempts
        self._base = backoff_base_s
        self._max_backoff = backoff_max_s
        self._clock = clock
        self._resolve = resolve

    async def run_once(self) -> list[JobOutcome]:
        """Process up to `batch_size` due jobs. Returns what happened to each."""
        outcomes: list[JobOutcome] = []
        for _ in range(self._batch):
            outcome = await self._run_next()
            if outcome is None:
                break
            outcomes.append(outcome)
        return outcomes

    async def _run_next(self) -> JobOutcome | None:
        async with self._sessions() as session:
            now = self._clock()
            job = await session.scalar(
                select(ScheduledJob)
                .where(ScheduledJob.status == JobStatus.PENDING, ScheduledJob.run_at <= now)
                .order_by(ScheduledJob.run_at, ScheduledJob.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                await session.rollback()
                return None
            # Read everything up front: a savepoint rollback may expire the instance, and an
            # expired attribute would need lazy IO.
            job_id, job_type, attempts = job.id, job.type, job.attempts
            payload = dict(job.payload or {})
            handler = self._resolve(job_type) if job_type else None
            if handler is None:
                log.error("scheduled_job_unknown_type", job_id=str(job_id), type=job_type)
                await self._set(session, job_id, status=JobStatus.FAILED, attempts=attempts + 1)
                await session.commit()
                return JobOutcome(job_id, job_type, JobStatus.FAILED, attempts + 1)
            try:
                async with session.begin_nested():
                    await handler(payload, session)
            except Exception as exc:
                attempts += 1
                limit = max_attempts_for(job_type or "") or self._max_attempts
                if attempts >= limit:
                    status = JobStatus.FAILED
                    if (give_up := on_failed_for(job_type or "")) is not None:
                        try:
                            async with session.begin_nested():
                                await give_up(payload, session)
                        except Exception:
                            log.exception("scheduled_job_on_failed_error", type=job_type)
                    log.error(
                        "scheduled_job_failed",
                        job_id=str(job_id),
                        type=job_type,
                        attempts=attempts,
                        error=type(exc).__name__,
                    )
                    await self._set(session, job_id, status=status, attempts=attempts)
                else:
                    status = JobStatus.PENDING
                    retry_at = now + backoff(attempts, self._base, self._max_backoff)
                    log.warning(
                        "scheduled_job_retry",
                        job_id=str(job_id),
                        type=job_type,
                        attempts=attempts,
                        error=type(exc).__name__,
                        retry_at=retry_at.isoformat(),
                    )
                    await self._set(
                        session, job_id, status=status, attempts=attempts, run_at=retry_at
                    )
                await session.commit()
                return JobOutcome(job_id, job_type, status, attempts)
            await self._set(session, job_id, status=JobStatus.DONE, attempts=attempts)
            await session.commit()
            log.info("scheduled_job_done", job_id=str(job_id), type=job_type)
            return JobOutcome(job_id, job_type, JobStatus.DONE, attempts)

    @staticmethod
    async def _set(
        session: AsyncSession,
        job_id: uuid.UUID,
        *,
        status: JobStatus,
        attempts: int,
        run_at: datetime | None = None,
    ) -> None:
        values: dict[str, object] = {"status": status, "attempts": attempts}
        if run_at is not None:
            values["run_at"] = run_at
        await session.execute(
            update(ScheduledJob).where(ScheduledJob.id == job_id).values(**values)
        )

    async def run_forever(self, interval_s: float = 30.0) -> None:
        """Poll every `interval_s`; a full batch is followed immediately by the next poll."""
        while True:
            try:
                n = len(await self.run_once())
            except Exception:
                log.exception("scheduler_poll_error")
                n = 0
            if n < self._batch:
                await asyncio.sleep(interval_s)
