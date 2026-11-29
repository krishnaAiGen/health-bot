"""Phase 9 exit criteria through AppointmentService with two FHIR hospitals (fake servers):

- hospital A down -> HospitalUnavailable for A, quickly once its circuit is open, while hospital
  B keeps booking; A recovers through a half-open probe;
- a replayed book with the same action_id never double-books at the hospital;
- adapter_config is stored encrypted and decrypted by the registry."""

from __future__ import annotations

import asyncio
import time as clock
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.service import AppointmentService
from app.config import Settings
from app.crypto import encrypt_json, generate_key
from app.db import new_id
from app.errors import HospitalUnavailable
from app.hospitals.models import Doctor, Hospital
from app.integrations.base import PatientDTO, SlotDTO
from app.integrations.circuit import CircuitState
from app.integrations.fhir import FhirAdapter
from app.integrations.registry import AdapterRegistry, ResilientAdapter
from app.integrations.rest import GenericRestAdapter
from app.patients.models import Patient
from tests.integration.fake_hospitals import TZ, FakeFhir, FakeRest, HostRouter, local

KEY = generate_key()
DAY = datetime.now(TZ).date() + timedelta(days=2)


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "encryption_key": SecretStr(KEY),
        "adapter_backoff_s": 0,
        "adapter_timeout_s": 2,
        "adapter_breaker_cooldown_s": 0.2,
    }
    return Settings(_env_file=None, **(base | kw))  # type: ignore[call-arg]


@dataclass
class Net:
    a: FakeFhir
    b: FakeFhir
    router: HostRouter
    hospital_a: uuid.UUID
    hospital_b: uuid.UUID
    doctor_a: uuid.UUID
    doctor_b: uuid.UUID
    patient: uuid.UUID
    registry: AdapterRegistry
    service: AppointmentService
    sessions: async_sessionmaker[AsyncSession]

    async def ref(self, appointment_id: uuid.UUID) -> str | None:
        async with self.sessions() as s:
            row = await s.get(Appointment, appointment_id)
            return None if row is None else row.external_ref


async def add_hospital(
    sessions: async_sessionmaker[AsyncSession],
    name: str,
    adapter_type: str,
    config: dict[str, Any] | None,
    *,
    key: str = KEY,
) -> uuid.UUID:
    async with sessions() as s:
        h = Hospital(
            id=new_id(),
            name=name,
            timezone="Asia/Kolkata",
            adapter_type=adapter_type,
            adapter_config=encrypt_json(config, key=key) if config is not None else None,
        )
        s.add(h)
        await s.commit()
        return h.id


async def add_doctor(
    sessions: async_sessionmaker[AsyncSession], hospital_id: uuid.UUID, ext: str
) -> uuid.UUID:
    async with sessions() as s:
        d = Doctor(
            id=new_id(),
            hospital_id=hospital_id,
            external_id=ext,
            name=ext,
            specialty="cardiology",
            branch="Main",
        )
        s.add(d)
        await s.commit()
        return d.id


@pytest.fixture
async def net(sessions: async_sessionmaker[AsyncSession], redis_client: Redis) -> Net:
    router = HostRouter()
    fakes = []
    for host in ("a.fhir.test", "b.fhir.test"):
        f = FakeFhir(host=host, token="tok")
        f.add_doctor("P1", "Anil Sharma")
        f.add_slots("P1", [DAY])
        router.add(host, f.handle)
        fakes.append(f)
    a, b = fakes
    cfg = {"auth": {"type": "bearer", "token": "tok"}}
    ha = await add_hospital(sessions, "A", "fhir", {"base_url": a.base_url, **cfg})
    hb = await add_hospital(sessions, "B", "fhir", {"base_url": b.base_url, **cfg})
    da, db = await add_doctor(sessions, ha, "P1"), await add_doctor(sessions, hb, "P1")
    async with sessions() as s:
        p = Patient(id=new_id(), phone="+919800000001", name="Asha", preferred_language="en")
        s.add(p)
        await s.commit()
    registry = AdapterRegistry(sessions, settings=settings(), transport=router.transport)
    service = AppointmentService(sessions, redis_client, registry)
    return Net(a, b, router, ha, hb, da, db, p.id, registry, service, sessions)


async def book(
    net: Net,
    doctor: uuid.UUID,
    hospital: uuid.UUID,
    start: datetime,
    action: uuid.UUID | None = None,
) -> Any:
    hold = await net.service.hold(doctor, start, hospital_scope=hospital)
    return await net.service.book(
        action_id=action or new_id(),
        patient_id=net.patient,
        booked_by=net.patient,
        doctor_id=doctor,
        slot_start=start,
        lock_token=hold.token,
        hospital_scope=hospital,
    )


async def test_hospital_a_down_circuit_opens_b_unaffected(net: Net) -> None:
    net.a.down = True
    for _ in range(2):  # 3 attempts each; the 5th failed attempt opens A's circuit
        with pytest.raises(HospitalUnavailable):
            await net.service.get_available_slots(
                net.doctor_a, DAY, DAY, hospital_scope=net.hospital_a
            )
    adapter_a = await net.registry.get(net.hospital_a)
    assert isinstance(adapter_a, ResilientAdapter)
    assert adapter_a.breaker.state is CircuitState.OPEN

    seen = len(net.a.requests)
    t0 = clock.perf_counter()
    with pytest.raises(HospitalUnavailable):
        await net.service.get_available_slots(net.doctor_a, DAY, DAY, hospital_scope=net.hospital_a)
    with pytest.raises(HospitalUnavailable):
        await book(net, net.doctor_a, net.hospital_a, local(DAY, time(9)))
    assert clock.perf_counter() - t0 < 0.15  # fails fast
    assert len(net.a.requests) == seen  # A was not even contacted

    # Hospital B books normally meanwhile.
    r = await net.service.get_available_slots(net.doctor_b, DAY, DAY, hospital_scope=net.hospital_b)
    assert len(r.slots) == 3
    appt = await book(net, net.doctor_b, net.hospital_b, r.slots[0].start)
    assert appt.status == AppointmentStatus.CONFIRMED
    assert [x["id"] for x in net.b.live_appointments()] == [await net.ref(appt.id)]
    adapter_b = await net.registry.get(net.hospital_b)
    assert isinstance(adapter_b, ResilientAdapter)
    assert adapter_b.breaker.state is CircuitState.CLOSED

    # A comes back: after the cool-down one probe closes the circuit.
    net.a.down = False
    await _sleep(0.25)
    r = await net.service.get_available_slots(net.doctor_a, DAY, DAY, hospital_scope=net.hospital_a)
    assert len(r.slots) == 3 and adapter_a.breaker.state is CircuitState.CLOSED


async def test_booking_at_hospital_returning_5xx_stays_held_then_reconciles(
    net: Net, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """A 5xx after retries is ambiguous (the hospital may have booked), so the slot stays HELD
    and the patient is told it is pending; once the hospital recovers, the reconcile job
    finishes the same booking (same idempotency key) instead of creating a second one."""
    from app.errors import BookingPending

    start = local(DAY, time(9))
    await net.service.get_available_slots(net.doctor_a, DAY, DAY, hospital_scope=net.hospital_a)
    hold = await net.service.hold(net.doctor_a, start, hospital_scope=net.hospital_a)
    net.a.down = True  # slots are cached; the hospital starts failing before the book call
    with pytest.raises(BookingPending):
        await net.service.book(
            action_id=new_id(),
            patient_id=net.patient,
            booked_by=net.patient,
            doctor_id=net.doctor_a,
            slot_start=start,
            lock_token=hold.token,
            hospital_scope=net.hospital_a,
        )
    async with sessions() as s:
        appt_id, status = (await s.execute(select(Appointment.id, Appointment.status))).one()
    assert status == AppointmentStatus.HELD
    # While the circuit is open the reconcile job must not abandon the row: it retries.
    adapter_a = await net.registry.get(net.hospital_a)
    if adapter_a.breaker.state is CircuitState.OPEN:  # type: ignore[attr-defined]
        with pytest.raises(BookingPending):
            await net.service.reconcile_held(appt_id)
        async with sessions() as s:
            assert await s.scalar(select(Appointment.status)) == AppointmentStatus.HELD
    net.a.down = False
    await asyncio.sleep(0.25)  # breaker cool-down in this fixture is 0.2 s
    await net.service.reconcile_held(appt_id)
    async with sessions() as s:
        statuses = list(await s.scalars(select(Appointment.status)))
    assert statuses == [AppointmentStatus.CONFIRMED]


async def test_replayed_book_does_not_double_book(net: Net) -> None:
    start = local(DAY, time(9, 30))
    action = new_id()
    first = await book(net, net.doctor_b, net.hospital_b, start, action)
    again = await net.service.book(
        action_id=action,
        patient_id=net.patient,
        booked_by=net.patient,
        doctor_id=net.doctor_b,
        slot_start=start,
        lock_token="stale-token",
        hospital_scope=net.hospital_b,
    )
    assert again.id == first.id and await net.ref(again.id) == await net.ref(first.id)
    assert len(net.b.appointments) == 1


async def test_crash_after_hospital_booking_is_finished_by_replay(
    net: Net, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """The process dies after the hospital booked but before CONFIRMED: the HELD row stays, and
    the replay (or reconcile job) finds the hospital's Appointment by identifier."""
    real = await net.registry.get(net.hospital_b)

    class CrashAfterBook:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
            await real.book(slot, patient, idem_key)
            raise RuntimeError("worker killed")

    net.registry.override(net.hospital_b, CrashAfterBook())  # type: ignore[arg-type]
    start = local(DAY, time(17))
    action = new_id()
    with pytest.raises(RuntimeError):
        await book(net, net.doctor_b, net.hospital_b, start, action)
    async with sessions() as s:
        held = await s.scalar(select(Appointment).where(Appointment.action_id == action))
    assert held is not None and held.status == AppointmentStatus.HELD
    assert len(net.b.appointments) == 1

    net.registry.override(net.hospital_b, real)
    done = await net.service.book(
        action_id=action,
        patient_id=net.patient,
        booked_by=net.patient,
        doctor_id=net.doctor_b,
        slot_start=start,
        lock_token="whatever",
        hospital_scope=net.hospital_b,
    )
    assert done.status == AppointmentStatus.CONFIRMED
    assert len(net.b.appointments) == 1 and await net.ref(done.id) in net.b.appointments


async def test_lost_reply_on_book_is_retried_without_double_booking(net: Net) -> None:
    net.b.timeout_after_create = 1
    appt = await book(net, net.doctor_b, net.hospital_b, local(DAY, time(9)))
    assert appt.status == AppointmentStatus.CONFIRMED
    assert list(net.b.appointments) == [await net.ref(appt.id)]


async def test_cancel_through_service_cancels_at_hospital(net: Net) -> None:
    appt = await book(net, net.doctor_b, net.hospital_b, local(DAY, time(9)))
    await net.service.cancel(
        action_id=new_id(),
        appointment_id=appt.id,
        actor_id=net.patient,
        hospital_scope=net.hospital_b,
    )
    assert net.b.appointments[await net.ref(appt.id)]["status"] == "cancelled"


# --------------------------------------------------------------------------- encrypted config


async def test_config_is_stored_encrypted_and_decrypted_by_registry(
    net: Net, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with sessions() as s:
        raw = await s.scalar(select(Hospital.adapter_config).where(Hospital.id == net.hospital_a))
    assert raw is not None
    assert b"a.fhir.test" not in raw and b"tok" not in raw and b"bearer" not in raw
    adapter = await net.registry.get(net.hospital_a)
    assert isinstance(adapter, ResilientAdapter) and isinstance(adapter.inner, FhirAdapter)
    assert adapter.inner.cfg.base_url == net.a.base_url
    assert adapter is await net.registry.get(net.hospital_a)  # cached: one breaker per hospital


async def test_wrong_key_missing_or_bad_config_is_unavailable(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    reg = AdapterRegistry(sessions, settings=settings())
    other_key = await add_hospital(
        sessions, "K", "fhir", {"base_url": "https://x.test/fhir"}, key=generate_key()
    )
    missing = await add_hospital(sessions, "M", "fhir", None)
    invalid = await add_hospital(
        sessions,
        "I",
        "fhir",
        {"base_url": "http://plain.example/fhir", "auth": {"type": "bearer", "token": "SECRET"}},
    )
    unknown = await add_hospital(sessions, "U", "soap", {"base_url": "https://x.test"})
    for hid in (other_key, missing, invalid, unknown):
        with pytest.raises(HospitalUnavailable) as info:
            await reg.get(hid)
        assert "SECRET" not in str(info.value.detail)
    no_key = AdapterRegistry(sessions, settings=settings(encryption_key=SecretStr("")))
    with pytest.raises(HospitalUnavailable, match="ENCRYPTION_KEY"):
        await no_key.get(other_key)


async def test_registry_builds_rest_adapter_and_invalidate_rebuilds(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeRest()
    router = HostRouter()
    router.add(fake.host, fake.handle)
    hid = await add_hospital(sessions, "R", "rest", fake.config())
    reg = AdapterRegistry(sessions, settings=settings(), transport=router.transport)
    a = await reg.get(hid)
    assert isinstance(a, ResilientAdapter) and isinstance(a.inner, GenericRestAdapter)
    fake.add_doctor("D1", "Dr. One")
    assert [d.external_id for d in await a.list_doctors()] == ["D1"]
    new_cfg = fake.config(idempotency_header="X-Other")
    async with sessions() as s:
        await s.execute(
            update(Hospital)
            .where(Hospital.id == hid)
            .values(adapter_config=encrypt_json(new_cfg, key=KEY))
        )
        await s.commit()
    await reg.invalidate(hid)
    b = await reg.get(hid)
    assert b is not a and isinstance(b, ResilientAdapter)
    assert isinstance(b.inner, GenericRestAdapter)
    assert b.inner.cfg.idempotency_header == "X-Other"
    await reg.aclose()


async def test_mock_still_supported(sessions: async_sessionmaker[AsyncSession]) -> None:
    hid = await add_hospital(sessions, "Mock", "mock", None)
    a = await AdapterRegistry(sessions, settings=settings()).get(hid)
    assert isinstance(a, ResilientAdapter)
    assert await a.find_booking("nothing") is None


async def _sleep(s: float) -> None:
    import asyncio

    await asyncio.sleep(s)
