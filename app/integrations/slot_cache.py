"""Redis slot cache: `slots:{doctor_id}:{date}` -> JSON list of SlotDTO, TTL 10 min (PRD 8.2)."""

from __future__ import annotations

import json
import uuid
from datetime import date

from redis.asyncio import Redis

from app.integrations.base import SlotDTO

SLOT_CACHE_TTL_S = 600


def cache_key(doctor_id: uuid.UUID, day: date) -> str:
    return f"slots:{doctor_id}:{day.isoformat()}"


class SlotCache:
    def __init__(self, redis: Redis, ttl_s: int = SLOT_CACHE_TTL_S) -> None:
        self._redis = redis
        self._ttl = ttl_s

    async def get(self, doctor_id: uuid.UUID, day: date) -> list[SlotDTO] | None:
        raw = await self._redis.get(cache_key(doctor_id, day))
        if raw is None:
            return None
        return [SlotDTO.model_validate(item) for item in json.loads(raw)]

    async def put(self, doctor_id: uuid.UUID, day: date, slots: list[SlotDTO]) -> None:
        payload = json.dumps([s.model_dump(mode="json") for s in slots])
        await self._redis.set(cache_key(doctor_id, day), payload, ex=self._ttl)

    async def invalidate(self, doctor_id: uuid.UUID, day: date) -> None:
        await self._redis.delete(cache_key(doctor_id, day))
