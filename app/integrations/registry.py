"""AdapterRegistry.get(hospital_id) -> HospitalAdapter, built from `hospitals.adapter_type` and
the decrypted `hospitals.adapter_config` (PRD 7.4, 8.1).

Every adapter is wrapped in ResilientAdapter: per-attempt timeout, bounded retry of transport
errors (tenacity) and a circuit breaker owned by that hospital's adapter instance, so one
hospital being down never slows another (PRD 10)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any, TypeVar

import httpx
import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.config import Settings, get_settings
from app.crypto import CryptoError, decrypt_json
from app.errors import HospitalUnavailable, NotFound
from app.hospitals.models import Hospital
from app.integrations.base import (
    AdapterError,
    AdapterRejected,
    DoctorDTO,
    HospitalAdapter,
    PatientDTO,
    ReconcilableAdapter,
    SlotDTO,
    SlotTakenAtHospital,
)
from app.integrations.circuit import CircuitBreaker, CircuitOpen
from app.integrations.fhir import FhirAdapter, FhirConfig
from app.integrations.mock import MockAdapter
from app.integrations.rest import GenericRestAdapter, RestConfig

log = structlog.get_logger(__name__)

T = TypeVar("T")

# Only transport-level failures are retried; programming errors and SlotTakenAtHospital
# propagate at once. AdapterRejected (4xx, bad reply) and CircuitOpen are AdapterErrors that are
# deliberately not retried.
RETRYABLE: tuple[type[Exception], ...] = (TimeoutError, ConnectionError, OSError, AdapterError)
NOT_RETRYABLE: tuple[type[Exception], ...] = (AdapterRejected, CircuitOpen)

ADAPTER_TIMEOUT_S = 8.0
ADAPTER_RETRIES = 2

REAL_ADAPTER_TYPES = ("fhir", "rest")


def _retryable(exc: BaseException) -> bool:
    return isinstance(exc, RETRYABLE) and not isinstance(exc, NOT_RETRYABLE)


class ResilientAdapter:
    """Timeout + bounded retry + circuit breaker around any adapter (PRD 7.1 step 2, 7.4).

    Each attempt is timed out separately and counts once for the breaker; SlotTakenAtHospital is
    a healthy answer, not a failure. Retries reuse the same idempotency key, so a retried book
    never double-books. An open circuit fails fast with CircuitOpen (an AdapterError, which the
    appointment service maps to HospitalUnavailable)."""

    def __init__(
        self,
        inner: HospitalAdapter,
        *,
        timeout_s: float = ADAPTER_TIMEOUT_S,
        retries: int = ADAPTER_RETRIES,
        backoff_s: float = 0.2,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.inner = inner
        self._timeout = timeout_s
        self._retries = retries
        self._backoff = backoff_s
        self.breaker = breaker or CircuitBreaker()

    async def _attempt(self, fn: Callable[[], Awaitable[T]]) -> T:
        self.breaker.before_call()
        try:
            result = await asyncio.wait_for(fn(), timeout=self._timeout)
        except (SlotTakenAtHospital, AdapterRejected):
            # The hospital answered (slot taken, 4xx, bad request): it is up, so this is not a
            # breaker failure; otherwise a few stale ids in the sync loop would open the circuit.
            self.breaker.record_success()
            raise
        except asyncio.CancelledError:
            self.breaker.release_probe()
            raise
        except Exception:
            self.breaker.record_failure()
            raise
        self.breaker.record_success()
        return result

    async def _call(self, fn: Callable[[], Awaitable[T]]) -> T:
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._retries + 1),
            wait=wait_exponential(multiplier=self._backoff, min=0, max=self._backoff * 8),
            retry=retry_if_exception(_retryable),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._attempt(fn)
        except NOT_RETRYABLE:
            raise
        except RETRYABLE as exc:  # timeouts, connection errors, hospital 5xx: gave up
            raise AdapterError(type(exc).__name__) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def list_doctors(self) -> list[DoctorDTO]:
        return await self._call(self.inner.list_doctors)

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        return await self._call(lambda: self.inner.get_slots(doctor_ext_id, start, end))

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        return await self._call(lambda: self.inner.book(slot, patient, idem_key))

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        await self._call(lambda: self.inner.cancel(external_ref, idem_key))

    async def find_booking(self, idem_key: str) -> str | None:
        """Reconciliation: the hospital's booking for this idempotency key, if any. None when
        the wrapped adapter cannot look bookings up."""
        inner = self.inner
        if not isinstance(inner, ReconcilableAdapter):
            return None
        return await self._call(lambda: inner.find_booking(idem_key))

    async def aclose(self) -> None:
        close = getattr(self.inner, "aclose", None)
        if close is not None:
            await close()


class AdapterRegistry:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """`transport` replaces the network for fhir/rest adapters (tests: httpx.MockTransport)."""
        self._sessions = sessions
        self._settings = settings
        self._transport = transport
        self._cache: dict[uuid.UUID, HospitalAdapter] = {}

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    def override(self, hospital_id: uuid.UUID, adapter: HospitalAdapter) -> None:
        """Install a specific adapter (tests, or a hospital being migrated)."""
        self._cache[hospital_id] = adapter

    async def invalidate(self, hospital_id: uuid.UUID) -> None:
        """Drop a cached adapter (e.g. its config changed); the next get() rebuilds it."""
        adapter = self._cache.pop(hospital_id, None)
        await _close(adapter)

    async def aclose(self) -> None:
        adapters = list(self._cache.values())
        self._cache.clear()
        for a in adapters:
            await _close(a)

    async def get(self, hospital_id: uuid.UUID) -> HospitalAdapter:
        if hospital_id in self._cache:
            return self._cache[hospital_id]
        async with self._sessions() as s:
            hospital = await s.get(Hospital, hospital_id)
        if hospital is None:
            raise NotFound("I couldn't find that hospital.")
        adapter = self._wrap(self._build(hospital), hospital)
        # Two concurrent first calls may both build; keep one so the breaker is shared.
        kept = self._cache.setdefault(hospital_id, adapter)
        if kept is not adapter:
            await _close(adapter)
        return kept

    def _build(self, hospital: Hospital) -> HospitalAdapter:
        kind = hospital.adapter_type
        if kind == "mock":
            return MockAdapter(self._sessions, hospital.id, hospital.timezone)
        if kind not in REAL_ADAPTER_TYPES:
            raise HospitalUnavailable(detail=f"adapter_type {kind!r} unavailable")
        config = self._config(hospital)
        try:
            if kind == "fhir":
                return FhirAdapter(
                    FhirConfig.model_validate(config),
                    timezone=hospital.timezone,
                    transport=self._transport,
                )
            return GenericRestAdapter(
                RestConfig.model_validate(config),
                timezone=hospital.timezone,
                transport=self._transport,
            )
        except ValidationError as exc:
            # Field names only: the config holds credentials.
            fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
            log.error("adapter_config_invalid", hospital_id=str(hospital.id), fields=fields)
            raise HospitalUnavailable(detail="adapter config invalid") from None

    def _config(self, hospital: Hospital) -> dict[str, Any]:
        if not hospital.adapter_config:
            log.error("adapter_config_missing", hospital_id=str(hospital.id))
            raise HospitalUnavailable(detail="adapter config missing")
        try:
            config = decrypt_json(hospital.adapter_config, key=self.settings.encryption_key)
        except CryptoError as exc:
            log.error(
                "adapter_config_undecryptable",
                hospital_id=str(hospital.id),
                error=type(exc).__name__,
            )
            raise HospitalUnavailable(detail=str(exc)) from exc
        if not isinstance(config, dict):
            raise HospitalUnavailable(detail="adapter config is not a JSON object")
        return config

    def _wrap(self, inner: HospitalAdapter, hospital: Hospital) -> ResilientAdapter:
        st = self.settings
        return ResilientAdapter(
            inner,
            timeout_s=st.adapter_timeout_s,
            retries=st.adapter_retries,
            backoff_s=st.adapter_backoff_s,
            breaker=CircuitBreaker(
                name=f"{hospital.adapter_type}:{hospital.id}",
                failure_threshold=st.adapter_breaker_failures,
                window_s=st.adapter_breaker_window_s,
                cooldown_s=st.adapter_breaker_cooldown_s,
            ),
        )


async def _close(adapter: object) -> None:
    close = getattr(adapter, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # closing must never mask the real work
        log.warning("adapter_close_failed", exc_info=True)
