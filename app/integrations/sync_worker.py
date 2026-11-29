"""Hospital sync worker (PRD 7.4).

- Slots: every `slot_sync_interval_s` (5 min), per hospital and active doctor, fetch free slots
  for the next `slot_sync_days` (14) local days in one adapter call and write the Redis slot
  cache per day, empty days included, so reads are served from cache.
- Doctors: once per `doctor_sync_interval_s` (daily), upsert `doctors` on
  (hospital_id, external_id) and deactivate doctors the hospital no longer lists.

Hospitals are processed one after another and every failure is contained to its hospital (and
its breaker), so one hospital being down only costs a fast CircuitOpen per remaining doctor.
Redis `SET NX` keys make each hospital's run single-flight across worker replicas.

Wire it from the worker process with `run_sync_forever(sessions, redis, registry)`."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db import new_id, utcnow
from app.errors import DomainError
from app.hospitals.models import Doctor, Hospital
from app.hospitals.service import normalize_specialty
from app.integrations.base import AdapterError, SlotDTO
from app.integrations.registry import AdapterRegistry
from app.integrations.slot_cache import SlotCache

log = structlog.get_logger(__name__)


def slot_sync_key(hospital_id: uuid.UUID) -> str:
    return f"sync:slots:{hospital_id}"


def doctor_sync_key(hospital_id: uuid.UUID) -> str:
    return f"sync:doctors:{hospital_id}"


@dataclass
class SlotSyncResult:
    hospital_id: uuid.UUID
    doctors: int = 0
    days_written: int = 0
    failed_doctors: list[str] = field(default_factory=list)
    skipped: bool = False


@dataclass
class DoctorSyncResult:
    hospital_id: uuid.UUID
    upserted: int = 0
    deactivated: int = 0
    failed: bool = False
    skipped: bool = False


class SyncWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        registry: AdapterRegistry,
        *,
        settings: Settings | None = None,
        cache: SlotCache | None = None,
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._registry = registry
        self._settings = settings or get_settings()
        self._cache = cache or SlotCache(redis)

    async def _hospitals(self) -> list[Hospital]:
        async with self._sessions() as s:
            return list(await s.scalars(select(Hospital).order_by(Hospital.id)))

    async def _claim(self, key: str, ttl_s: int, force: bool) -> bool:
        if force:
            await self._redis.set(key, utcnow().isoformat(), ex=ttl_s)
            return True
        return bool(await self._redis.set(key, utcnow().isoformat(), ex=ttl_s, nx=True))

    # ------------------------------------------------------------------ slots

    async def sync_slots(
        self, hospital: Hospital, *, today: date | None = None, force: bool = False
    ) -> SlotSyncResult:
        result = SlotSyncResult(hospital.id)
        # Hold the key a little under one interval so the next tick may run again.
        ttl = max(self._settings.slot_sync_interval_s - 5, 1)
        if not await self._claim(slot_sync_key(hospital.id), ttl, force):
            result.skipped = True
            return result
        tz = ZoneInfo(hospital.timezone)
        first = today or datetime.now(tz).date()
        last = first + timedelta(days=self._settings.slot_sync_days - 1)
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        try:
            adapter = await self._registry.get(hospital.id)
        except DomainError:
            log.warning("slot_sync_no_adapter", hospital_id=str(hospital.id))
            result.failed_doctors.append("*")
            return result
        async with self._sessions() as s:
            doctors = list(
                await s.execute(
                    select(Doctor.id, Doctor.external_id).where(
                        Doctor.hospital_id == hospital.id, Doctor.active
                    )
                )
            )
        for doctor_id, external_id in doctors:
            result.doctors += 1
            try:
                slots = await adapter.get_slots(external_id, first, last)
            except AdapterError as exc:
                result.failed_doctors.append(external_id)
                log.warning(
                    "slot_sync_failed",
                    hospital_id=str(hospital.id),
                    doctor_external_id=external_id,
                    error=type(exc).__name__,
                )
                continue
            grouped: dict[date, list[SlotDTO]] = {d: [] for d in days}
            for slot in slots:
                local_day = slot.start.astimezone(tz).date()
                if local_day in grouped:
                    grouped[local_day].append(slot)
            for d, day_slots in grouped.items():
                await self._cache.put(doctor_id, d, day_slots)
                result.days_written += 1
        log.info(
            "slot_sync_done",
            hospital_id=str(hospital.id),
            doctors=result.doctors,
            failed=len(result.failed_doctors),
        )
        return result

    # ------------------------------------------------------------------ doctors

    async def sync_doctors(self, hospital: Hospital, *, force: bool = False) -> DoctorSyncResult:
        result = DoctorSyncResult(hospital.id)
        if not await self._claim(
            doctor_sync_key(hospital.id), self._settings.doctor_sync_interval_s, force
        ):
            result.skipped = True
            return result
        try:
            adapter = await self._registry.get(hospital.id)
            listed = await adapter.list_doctors()
        except (AdapterError, DomainError) as exc:
            # Let the next tick try again instead of waiting a whole day.
            await self._redis.delete(doctor_sync_key(hospital.id))
            log.warning(
                "doctor_sync_failed", hospital_id=str(hospital.id), error=type(exc).__name__
            )
            result.failed = True
            return result
        if not listed:
            # An empty list is far more likely a hospital glitch than every doctor leaving.
            log.warning("doctor_sync_empty_list_ignored", hospital_id=str(hospital.id))
            return result
        seen = {d.external_id for d in listed}
        async with self._sessions() as s:
            for dto in listed:
                values = {
                    "name": dto.name,
                    "specialty": normalize_specialty(dto.specialty),
                    "branch": dto.branch,
                    "gender": dto.gender,
                    "languages": list(dto.languages),
                    "active": True,
                }
                stmt = insert(Doctor).values(
                    id=new_id(), hospital_id=hospital.id, external_id=dto.external_id, **values
                )
                await s.execute(
                    stmt.on_conflict_do_update(constraint="uq_doctor_external", set_=values)
                )
                result.upserted += 1
            gone = await s.execute(
                update(Doctor)
                .where(
                    Doctor.hospital_id == hospital.id,
                    Doctor.active,
                    Doctor.external_id.not_in(seen),
                )
                .values(active=False)
                .returning(Doctor.id)
            )
            result.deactivated = len(gone.all())
            await s.commit()
        log.info(
            "doctor_sync_done",
            hospital_id=str(hospital.id),
            upserted=result.upserted,
            deactivated=result.deactivated,
        )
        return result

    # ------------------------------------------------------------------ loop

    async def run_once(self) -> tuple[list[DoctorSyncResult], list[SlotSyncResult]]:
        """One tick: doctor sync where due, then slot sync, for every hospital."""
        doctor_results: list[DoctorSyncResult] = []
        slot_results: list[SlotSyncResult] = []
        for hospital in await self._hospitals():
            for step in ("doctors", "slots"):
                try:
                    if step == "doctors":
                        doctor_results.append(await self.sync_doctors(hospital))
                    else:
                        slot_results.append(await self.sync_slots(hospital))
                except Exception:  # never let one hospital stop the loop
                    log.exception("sync_step_crashed", hospital_id=str(hospital.id), step=step)
        return doctor_results, slot_results


async def run_sync_forever(
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    registry: AdapterRegistry,
    *,
    settings: Settings | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Sync loop for the worker process. Returns when `stop` is set."""
    st = settings or get_settings()
    worker = SyncWorker(sessions, redis, registry, settings=st)
    stop = stop or asyncio.Event()
    log.info("sync_worker_started", interval_s=st.slot_sync_interval_s)
    while not stop.is_set():
        try:
            await worker.run_once()
        except Exception:
            log.exception("sync_tick_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=st.slot_sync_interval_s)
        except TimeoutError:
            pass
    log.info("sync_worker_stopped")
