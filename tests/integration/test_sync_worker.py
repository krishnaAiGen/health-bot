"""Sync worker (PRD 7.4): slot cache refresh per day, nightly doctor upsert, isolation."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.crypto import encrypt_json, generate_key
from app.db import new_id
from app.hospitals.models import Doctor, Hospital
from app.integrations.registry import AdapterRegistry
from app.integrations.slot_cache import SlotCache, cache_key
from app.integrations.sync_worker import (
    SyncWorker,
    doctor_sync_key,
    run_sync_forever,
    slot_sync_key,
)
from tests.integration.fake_hospitals import TZ, FakeFhir, HostRouter, local

KEY = generate_key()
TODAY = datetime.now(TZ).date()


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "encryption_key": SecretStr(KEY),
        "adapter_backoff_s": 0,
        "adapter_retries": 0,
        "slot_sync_days": 14,
    }
    return Settings(_env_file=None, **(base | kw))  # type: ignore[call-arg]


async def fhir_hospital(
    sessions: async_sessionmaker[AsyncSession], fake: FakeFhir, name: str
) -> Hospital:
    async with sessions() as s:
        h = Hospital(
            id=new_id(),
            name=name,
            timezone="Asia/Kolkata",
            adapter_type="fhir",
            adapter_config=encrypt_json({"base_url": fake.base_url}, key=KEY),
        )
        s.add(h)
        await s.commit()
        return h


async def doctors_of(
    sessions: async_sessionmaker[AsyncSession], hospital_id: uuid.UUID
) -> dict[str, Doctor]:
    async with sessions() as s:
        rows = await s.scalars(select(Doctor).where(Doctor.hospital_id == hospital_id))
        return {d.external_id: d for d in rows}


@pytest.fixture
def router() -> HostRouter:
    return HostRouter()


@pytest.fixture
def fake(router: HostRouter) -> FakeFhir:
    f = FakeFhir(host="sync.fhir.test")
    f.add_doctor("P1", "Anil Sharma", specialty="Cardiologist", gender="male")
    f.add_doctor("P2", "Priya Nair", specialty="Orthopaedics")
    f.add_slots("P1", [TODAY + timedelta(days=1), TODAY + timedelta(days=13)])
    f.add_slots("P1", [TODAY + timedelta(days=14)])  # outside the 14-day window
    router.add(f.host, f.handle)
    return f


def worker(
    sessions: async_sessionmaker[AsyncSession], redis: Redis, router: HostRouter, **kw: Any
) -> SyncWorker:
    st = settings(**kw)
    reg = AdapterRegistry(sessions, settings=st, transport=router.transport)
    return SyncWorker(sessions, redis, reg, settings=st)


async def test_doctor_sync_upserts_and_deactivates(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
    fake: FakeFhir,
) -> None:
    h = await fhir_hospital(sessions, fake, "H")
    async with sessions() as s:
        s.add_all(
            [
                Doctor(id=new_id(), hospital_id=h.id, external_id="P1", name="old name"),
                Doctor(id=new_id(), hospital_id=h.id, external_id="LEFT", name="Dr. Left"),
            ]
        )
        await s.commit()
    before = await doctors_of(sessions, h.id)
    w = worker(sessions, redis_client, router)
    r = await w.sync_doctors(h)
    assert (r.upserted, r.deactivated, r.failed) == (2, 1, False)
    docs = await doctors_of(sessions, h.id)
    assert docs["P1"].id == before["P1"].id  # updated in place, same domain id
    assert docs["P1"].name == "Dr. Anil Sharma" and docs["P1"].specialty == "cardiology"
    assert docs["P2"].specialty == "orthopedics" and docs["P2"].active
    assert docs["LEFT"].active is False

    # Daily: a second run within the interval is skipped; force runs it.
    assert (await w.sync_doctors(h)).skipped
    fake.add_doctor("LEFT", "Dr. Left")  # rejoins
    r = await w.sync_doctors(h, force=True)
    assert (await doctors_of(sessions, h.id))["LEFT"].active
    assert await redis_client.ttl(doctor_sync_key(h.id)) > 3600


async def test_doctor_sync_ignores_empty_list_and_retries_failures(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
    fake: FakeFhir,
) -> None:
    h = await fhir_hospital(sessions, fake, "H")
    w = worker(sessions, redis_client, router)
    await w.sync_doctors(h)
    fake.roles.clear()
    r = await w.sync_doctors(h, force=True)
    assert r.deactivated == 0
    assert all(d.active for d in (await doctors_of(sessions, h.id)).values())
    fake.down = True
    r = await w.sync_doctors(h, force=True)
    assert r.failed and not await redis_client.exists(doctor_sync_key(h.id))


async def test_slot_sync_writes_cache_per_day_for_14_days(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
    fake: FakeFhir,
) -> None:
    h = await fhir_hospital(sessions, fake, "H")
    w = worker(sessions, redis_client, router)
    await w.sync_doctors(h)
    docs = await doctors_of(sessions, h.id)
    r = await w.sync_slots(h, today=TODAY)
    assert r.doctors == 2 and r.failed_doctors == [] and r.days_written == 28
    cache = SlotCache(redis_client)
    p1 = docs["P1"].id
    day1 = await cache.get(p1, TODAY + timedelta(days=1))
    assert day1 is not None and [s.start for s in day1] == [
        local(TODAY + timedelta(days=1), t) for t in (time(9), time(9, 30), time(17))
    ]
    assert await cache.get(p1, TODAY + timedelta(days=2)) == []  # empty days cached too
    assert len(await cache.get(p1, TODAY + timedelta(days=13)) or []) == 3
    assert not await redis_client.exists(cache_key(p1, TODAY + timedelta(days=14)))
    assert 0 < await redis_client.ttl(cache_key(p1, TODAY)) <= 600
    # One Slot search per doctor covers the whole 14-day window.
    slot_calls = [q for q in fake.requests if q.url.path.endswith("/Slot")]
    assert len(slot_calls) == 2
    # single-flight per interval
    assert (await w.sync_slots(h, today=TODAY)).skipped
    assert await redis_client.exists(slot_sync_key(h.id))


async def test_one_hospital_down_does_not_stop_others(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
    fake: FakeFhir,
) -> None:
    broken = FakeFhir(host="broken.fhir.test", down=True)
    router.add(broken.host, broken.handle)
    good = await fhir_hospital(sessions, fake, "Good")
    bad = await fhir_hospital(sessions, broken, "Bad")
    async with sessions() as s:
        for i in range(8):
            s.add(Doctor(id=new_id(), hospital_id=bad.id, external_id=f"B{i}", name=f"B{i}"))
        await s.commit()
    w = worker(sessions, redis_client, router, adapter_breaker_failures=3)
    doctor_results, slot_results = await w.run_once()
    by_h = {r.hospital_id: r for r in slot_results}
    assert by_h[bad.id].failed_doctors == [f"B{i}" for i in range(8)]
    # list_doctors + 2 slot fetches = 3 failures open the breaker; the other 6 fail fast
    assert len(broken.requests) == 3
    assert by_h[good.id].failed_doctors == [] and by_h[good.id].doctors == 2
    assert {r.hospital_id: r.failed for r in doctor_results} == {good.id: False, bad.id: True}


async def test_mock_hospital_and_unbuildable_adapter(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
) -> None:
    async with sessions() as s:
        h = Hospital(id=new_id(), name="NoCfg", timezone="Asia/Kolkata", adapter_type="fhir")
        s.add(h)
        await s.commit()
    w = worker(sessions, redis_client, router)
    r = await w.sync_slots(h)
    assert r.failed_doctors == ["*"]
    assert (await w.sync_doctors(h)).failed


async def test_run_sync_forever_ticks_and_stops(
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    router: HostRouter,
    fake: FakeFhir,
) -> None:
    h = await fhir_hospital(sessions, fake, "H")
    st = settings(slot_sync_interval_s=10)
    reg = AdapterRegistry(sessions, settings=st, transport=router.transport)
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_sync_forever(sessions, redis_client, reg, settings=st, stop=stop)
    )
    for _ in range(100):
        if await redis_client.exists(slot_sync_key(h.id)):
            break
        await asyncio.sleep(0.02)
    docs = await doctors_of(sessions, h.id)
    assert set(docs) == {"P1", "P2"}
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert await SlotCache(redis_client).get(docs["P1"].id, TODAY + timedelta(days=1))
