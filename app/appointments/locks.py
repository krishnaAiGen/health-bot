"""Slot holds as Redis locks: `lock:slot:{doctor_id}:{start_iso}` (PRD 7.1, 8.2)."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.errors import SlotUnavailable

# Only the owner may delete: compare the token, then delete, atomically.
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

# Keep (or re-take) a hold we own: extend if ours, take it if free, fail if someone else's.
_ENSURE = """
local cur = redis.call('get', KEYS[1])
if cur == ARGV[1] then
  redis.call('expire', KEYS[1], ARGV[2])
  return 1
end
if not cur then
  redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2])
  return 1
end
return 0
"""


def lock_key(doctor_id: uuid.UUID, start: datetime) -> str:
    if start.tzinfo is None:
        raise ValueError("slot start must be timezone-aware")
    return f"lock:slot:{doctor_id}:{start.astimezone(UTC).isoformat()}"


class SlotLocks:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def hold(self, doctor_id: uuid.UUID, start: datetime, ttl_s: int) -> str:
        token = secrets.token_hex(16)
        ok = await self._redis.set(lock_key(doctor_id, start), token, nx=True, ex=ttl_s)
        if not ok:
            raise SlotUnavailable()
        return token

    async def release(self, doctor_id: uuid.UUID, start: datetime, token: str) -> bool:
        deleted = await self._redis.eval(_RELEASE, 1, lock_key(doctor_id, start), token)
        return bool(deleted)

    async def ensure(self, doctor_id: uuid.UUID, start: datetime, token: str, ttl_s: int) -> bool:
        """True if `token` owns the hold afterwards. Lets a booking survive a hold that expired
        while the patient was deciding, as long as nobody else took the slot meanwhile."""
        ok = await self._redis.eval(_ENSURE, 1, lock_key(doctor_id, start), token, ttl_s)
        return bool(ok)

    async def holder(self, doctor_id: uuid.UUID, start: datetime) -> str | None:
        value = await self._redis.get(lock_key(doctor_id, start))
        return str(value) if value is not None else None

    async def held_starts(self, doctor_id: uuid.UUID, starts: list[datetime]) -> set[datetime]:
        if not starts:
            return set()
        values = await self._redis.mget([lock_key(doctor_id, s) for s in starts])
        return {s for s, v in zip(starts, values, strict=True) if v is not None}


class Mutex:
    """Short-lived Redis mutex for one entity (e.g. `lock:appt:{id}` during cancel/reschedule)."""

    def __init__(self, redis: Redis, key: str, ttl_s: int = 60) -> None:
        self._redis = redis
        self.key = key
        self._ttl = ttl_s
        self._token = secrets.token_hex(16)

    async def acquire(self) -> bool:
        return bool(await self._redis.set(self.key, self._token, nx=True, ex=self._ttl))

    async def release(self) -> None:
        await self._redis.eval(_RELEASE, 1, self.key, self._token)
