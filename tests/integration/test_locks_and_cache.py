"""Slot holds (SET NX EX + Lua compare-and-delete) and the slot cache."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime

from redis.asyncio import Redis

from app.appointments.locks import SlotLocks, lock_key
from app.errors import SlotUnavailable
from app.integrations.base import SlotDTO
from app.integrations.slot_cache import SlotCache, cache_key

DOC = uuid.uuid4()
START = datetime(2026, 12, 2, 11, 30, tzinfo=UTC)


async def test_only_one_concurrent_hold_wins(redis_client: Redis) -> None:
    locks = SlotLocks(redis_client)
    results = await asyncio.gather(
        *[locks.hold(DOC, START, 120) for _ in range(10)], return_exceptions=True
    )
    tokens = [r for r in results if isinstance(r, str)]
    assert len(tokens) == 1
    assert all(isinstance(r, SlotUnavailable) for r in results if not isinstance(r, str))
    assert 0 < await redis_client.ttl(lock_key(DOC, START)) <= 120


async def test_release_requires_the_owner_token(redis_client: Redis) -> None:
    locks = SlotLocks(redis_client)
    token = await locks.hold(DOC, START, 120)
    assert not await locks.release(DOC, START, "someone-else")
    assert await locks.holder(DOC, START) == token
    assert await locks.release(DOC, START, token)
    assert await locks.holder(DOC, START) is None


async def test_ensure_extends_own_retakes_free_and_refuses_foreign(redis_client: Redis) -> None:
    locks = SlotLocks(redis_client)
    token = await locks.hold(DOC, START, 5)
    assert await locks.ensure(DOC, START, token, 120)
    assert await redis_client.ttl(lock_key(DOC, START)) > 5
    await redis_client.delete(lock_key(DOC, START))  # hold expired
    assert await locks.ensure(DOC, START, token, 120)  # nobody took it: re-taken
    await redis_client.set(lock_key(DOC, START), "other")
    assert not await locks.ensure(DOC, START, token, 120)


async def test_lock_key_is_utc_normalised() -> None:
    from zoneinfo import ZoneInfo

    local = START.astimezone(ZoneInfo("Asia/Kolkata"))
    assert lock_key(DOC, local) == lock_key(DOC, START)


async def test_slot_cache_round_trip_ttl_and_invalidate(redis_client: Redis) -> None:
    cache = SlotCache(redis_client)
    day = date(2026, 12, 2)
    assert await cache.get(DOC, day) is None
    slot = SlotDTO(doctor_external_id="X", start=START, end=START, branch="Bandra")
    await cache.put(DOC, day, [slot])
    assert await cache.get(DOC, day) == [slot]
    assert 0 < await redis_client.ttl(cache_key(DOC, day)) <= 600
    await cache.put(DOC, day, [])
    assert await cache.get(DOC, day) == []  # an empty day is cached too
    await cache.invalidate(DOC, day)
    assert await cache.get(DOC, day) is None
