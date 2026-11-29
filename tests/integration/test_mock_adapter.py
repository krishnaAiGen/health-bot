"""MockAdapter over `mock_slots`, and the timeout/retry wrapper."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.base import AdapterError, PatientDTO, SlotDTO, SlotTakenAtHospital
from app.integrations.mock import MockAdapter
from app.integrations.registry import AdapterRegistry, ResilientAdapter
from tests.helpers import World

PATIENT = PatientDTO(id=uuid.uuid4(), name="X")


def adapter(sessions: async_sessionmaker[AsyncSession], world: World) -> MockAdapter:
    return MockAdapter(sessions, world.hospital_id, "Asia/Kolkata")


async def test_lists_doctors_of_its_hospital_only(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    names = {d.name for d in await adapter(sessions, world).list_doctors()}
    assert names == {"Dr. Anil Sharma", "Dr. Priya Nair", "Dr. Rohan Mehta"}


async def test_book_is_idempotent_and_hides_the_slot(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    a = adapter(sessions, world)
    slots = await a.get_slots("D-SHARMA", world.day1, world.day1)
    assert len(slots) == 6 and slots[0].branch == "Bandra"
    ref = await a.book(slots[0], PATIENT, "k1")
    assert await a.book(slots[0], PATIENT, "k1") == ref
    with pytest.raises(SlotTakenAtHospital):
        await a.book(slots[0], PATIENT, "k2")
    assert len(await a.get_slots("D-SHARMA", world.day1, world.day1)) == 5
    await a.cancel(ref, "c1")
    await a.cancel(ref, "c1")  # idempotent
    assert len(await a.get_slots("D-SHARMA", world.day1, world.day1)) == 6


async def test_booking_a_nonexistent_slot_is_rejected(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    bogus = SlotDTO(doctor_external_id="D-SHARMA", start=world.at(0, 3), end=world.at(0, 4))
    with pytest.raises(SlotTakenAtHospital):
        await adapter(sessions, world).book(bogus, PATIENT, "k")


class Flaky:
    def __init__(self, failures: int, exc: Exception) -> None:
        self.failures, self.exc, self.calls = failures, exc, 0

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc


async def test_resilient_adapter_retries_then_succeeds() -> None:
    inner = Flaky(2, ConnectionError("down"))
    await ResilientAdapter(inner, backoff_s=0).cancel("r", "k")  # type: ignore[arg-type]
    assert inner.calls == 3


async def test_resilient_adapter_gives_up_with_adapter_error() -> None:
    inner = Flaky(5, ConnectionError("down"))
    with pytest.raises(AdapterError):
        await ResilientAdapter(inner, backoff_s=0).cancel("r", "k")  # type: ignore[arg-type]
    assert inner.calls == 3


async def test_resilient_adapter_does_not_retry_slot_taken() -> None:
    inner = Flaky(5, SlotTakenAtHospital("x"))
    with pytest.raises(SlotTakenAtHospital):
        await ResilientAdapter(inner, backoff_s=0).cancel("r", "k")  # type: ignore[arg-type]
    assert inner.calls == 1


async def test_resilient_adapter_times_out() -> None:
    class Slow:
        async def cancel(self, external_ref: str, idem_key: str) -> None:
            await asyncio.sleep(1)

    with pytest.raises(AdapterError):
        await ResilientAdapter(Slow(), timeout_s=0.01, retries=0).cancel("r", "k")  # type: ignore[arg-type]


async def test_registry_builds_and_caches_mock_adapters(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    reg = AdapterRegistry(sessions)
    a = await reg.get(world.hospital_id)
    assert a is await reg.get(world.hospital_id)
    assert isinstance(a, ResilientAdapter)
