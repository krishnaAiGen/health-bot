"""AdapterRegistry.get(hospital_id) -> HospitalAdapter, built from `hospitals.adapter_type`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import HospitalUnavailable, NotFound
from app.hospitals.models import Hospital
from app.integrations.base import (
    AdapterError,
    DoctorDTO,
    HospitalAdapter,
    PatientDTO,
    SlotDTO,
)
from app.integrations.mock import MockAdapter

T = TypeVar("T")

# Only transport-level failures are retried; programming errors and SlotTakenAtHospital
# propagate at once.
RETRYABLE: tuple[type[Exception], ...] = (TimeoutError, ConnectionError, OSError, AdapterError)

ADAPTER_TIMEOUT_S = 8.0
ADAPTER_RETRIES = 2


class ResilientAdapter:
    """Timeout + bounded retry around any adapter (PRD 7.1 step 2: 8 s, 2 retries).

    Retries reuse the same idempotency key, so a retried book never double-books. The circuit
    breaker from PRD 7.4 lands with the real adapters in phase 9."""

    def __init__(
        self,
        inner: HospitalAdapter,
        *,
        timeout_s: float = ADAPTER_TIMEOUT_S,
        retries: int = ADAPTER_RETRIES,
        backoff_s: float = 0.2,
    ) -> None:
        self.inner = inner
        self._timeout = timeout_s
        self._retries = retries
        self._backoff = backoff_s

    async def _call(self, fn: Callable[[], Awaitable[T]]) -> T:
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                return await asyncio.wait_for(fn(), timeout=self._timeout)
            except RETRYABLE as exc:  # timeouts, connection errors, hospital 5xx
                last = exc
                if attempt < self._retries:
                    await asyncio.sleep(self._backoff * (2**attempt))
        raise AdapterError(type(last).__name__) from last

    async def list_doctors(self) -> list[DoctorDTO]:
        return await self._call(self.inner.list_doctors)

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        return await self._call(lambda: self.inner.get_slots(doctor_ext_id, start, end))

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        return await self._call(lambda: self.inner.book(slot, patient, idem_key))

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        await self._call(lambda: self.inner.cancel(external_ref, idem_key))


class AdapterRegistry:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._cache: dict[uuid.UUID, HospitalAdapter] = {}

    def override(self, hospital_id: uuid.UUID, adapter: HospitalAdapter) -> None:
        """Install a specific adapter (tests, or a hospital being migrated)."""
        self._cache[hospital_id] = adapter

    async def get(self, hospital_id: uuid.UUID) -> HospitalAdapter:
        if hospital_id in self._cache:
            return self._cache[hospital_id]
        async with self._sessions() as s:
            hospital = await s.get(Hospital, hospital_id)
        if hospital is None:
            raise NotFound("I couldn't find that hospital.")
        if hospital.adapter_type != "mock":
            # fhir / rest adapters arrive in phase 9.
            raise HospitalUnavailable(detail=f"adapter_type {hospital.adapter_type!r} unavailable")
        adapter: HospitalAdapter = ResilientAdapter(
            MockAdapter(self._sessions, hospital.id, hospital.timezone)
        )
        self._cache[hospital_id] = adapter
        return adapter
