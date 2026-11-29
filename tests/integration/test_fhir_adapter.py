"""FhirAdapter against an in-memory FHIR R4 server (httpx.MockTransport, no network)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.integrations.base import AdapterError, AdapterRejected, PatientDTO, SlotTakenAtHospital
from app.integrations.fhir import FhirAdapter, FhirConfig
from app.integrations.registry import ResilientAdapter
from tests.integration.fake_hospitals import TZ, FakeFhir, HostRouter, local

DAY = datetime.now(TZ).date() + timedelta(days=2)
PATIENT = PatientDTO(id=uuid.uuid4(), name="Asha Verma", phone="+919800000001")


def make(fake: FakeFhir, **cfg: Any) -> FhirAdapter:
    router = HostRouter()
    router.add(fake.host, fake.handle)
    config = {"base_url": fake.base_url, **cfg}
    return FhirAdapter(
        FhirConfig.model_validate(config), timezone="Asia/Kolkata", transport=router.transport
    )


@pytest.fixture
def fake() -> FakeFhir:
    f = FakeFhir()
    f.add_doctor(
        "P1", "Anil Sharma", specialty="Cardiology", gender="male", languages=("en", "hi-IN")
    )
    f.add_doctor("P2", "Priya Nair", branch="Andheri")
    f.add_doctor("P3", "Gone Doctor", active=False)
    f.add_slots("P1", [DAY, DAY + timedelta(days=1)])
    f.add_slots("P2", [DAY])
    return f


async def first_slot(a: FhirAdapter, pid: str = "P1", day: date = DAY) -> Any:
    return (await a.get_slots(pid, day, day))[0]


async def test_list_doctors_maps_roles_and_practitioners(fake: FakeFhir) -> None:
    fake.page_size_cap = 2  # forces next-link paging
    docs = {d.external_id: d for d in await make(fake).list_doctors()}
    assert set(docs) == {"P1", "P2"}
    p1 = docs["P1"]
    assert p1.name == "Dr. Anil Sharma" and p1.specialty == "Cardiology"
    assert p1.branch == "Bandra" and p1.gender == "male" and p1.languages == ["en", "hi"]
    assert docs["P2"].branch == "Andheri"


async def test_get_slots_free_only_and_local_day_range(fake: FakeFhir) -> None:
    a = make(fake)
    slots = await a.get_slots("P1", DAY, DAY)
    assert [s.start for s in slots] == [
        local(DAY, t)
        for t in (datetime.strptime(x, "%H:%M").time() for x in ("09:00", "09:30", "17:00"))
    ]
    assert all(s.start.tzinfo is not None and s.doctor_external_id == "P1" for s in slots)
    two_days = await a.get_slots("P1", DAY, DAY + timedelta(days=1))
    assert len(two_days) == 6
    # Booking makes the slot busy, so it disappears.
    await a.book(slots[0], PATIENT, "k1")
    assert len(await a.get_slots("P1", DAY, DAY)) == 2
    assert await a.get_slots("UNKNOWN", DAY, DAY) == []


async def test_book_sets_identifier_slot_and_participants(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    ref = await a.book(slot, PATIENT, "action-1")
    appt = fake.appointments[ref]
    assert appt["status"] == "booked"
    assert appt["identifier"] == [{"system": "urn:hospital-agent:action-id", "value": "action-1"}]
    assert appt["slot"][0]["reference"].startswith("Slot/")
    actors = [p["actor"] for p in appt["participant"]]
    assert actors[0] == {"reference": "Practitioner/P1"}
    assert actors[1]["identifier"]["value"] == str(PATIENT.id)
    assert actors[1]["display"] == "Asha Verma"
    assert "+9198" not in str(appt)  # the phone number is not sent
    post = next(r for r in fake.requests if r.method == "POST")
    assert post.headers["If-None-Exist"].startswith("identifier=urn%3Ahospital-agent")


async def test_replayed_book_returns_existing_appointment(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    ref = await a.book(slot, PATIENT, "same-key")
    assert await a.book(slot, PATIENT, "same-key") == ref
    assert len(fake.appointments) == 1
    assert await a.find_booking("same-key") == ref
    assert await a.find_booking("other-key") is None


async def test_timeout_after_success_is_retried_without_double_booking(fake: FakeFhir) -> None:
    """The hospital commits, the reply is lost; the retry finds the Appointment by identifier."""
    inner = make(fake)
    slot = await first_slot(inner)
    fake.timeout_after_create = 1
    ref = await ResilientAdapter(inner, backoff_s=0).book(slot, PATIENT, "lost-reply")
    assert len(fake.appointments) == 1 and ref in fake.appointments


async def test_conditional_create_protects_when_search_misses(fake: FakeFhir) -> None:
    """Even if the identifier search is stale, If-None-Exist returns the existing resource."""
    a = make(fake)
    slot = await first_slot(a)
    ref = await a.book(slot, PATIENT, "k")
    real_search = a._by_identifier

    async def stale(idem_key: str) -> list[dict[str, Any]]:
        return []

    a._by_identifier = stale  # type: ignore[method-assign]
    for sl in fake.slots.values():
        sl["status"] = "free"  # e.g. a server that keeps overbookable slots free
    assert await a.book(slot, PATIENT, "k") == ref
    assert len(fake.appointments) == 1
    a._by_identifier = real_search  # type: ignore[method-assign]


async def test_slot_taken_by_someone_else(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    await a.book(slot, PATIENT, "first")
    with pytest.raises(SlotTakenAtHospital):
        await a.book(slot, PATIENT, "second")
    assert len(fake.appointments) == 1


async def test_conflict_on_create_is_slot_taken(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    original = fake._create

    def racing(request: httpx.Request) -> httpx.Response:
        for s in fake.slots.values():
            s["status"] = "busy"  # someone else won between our search and our create
        return original(request)

    fake._create = racing  # type: ignore[method-assign]
    with pytest.raises(SlotTakenAtHospital):
        await a.book(slot, PATIENT, "k")


async def test_cancel_is_idempotent_and_frees_slot(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    ref = await a.book(slot, PATIENT, "k")
    await a.cancel(ref, "c1")
    assert fake.appointments[ref]["status"] == "cancelled"
    assert fake.appointments[ref]["meta"]["versionId"] == "2"
    assert slot.start in {s.start for s in await a.get_slots("P1", DAY, DAY)}
    await a.cancel(ref, "c1")  # already cancelled: no second write
    assert fake.appointments[ref]["meta"]["versionId"] == "2"
    await a.cancel("does-not-exist", "c2")  # gone counts as done
    put = next(r for r in fake.requests if r.method == "PUT")
    assert put.headers["If-Match"] == 'W/"1"'


async def test_cancelled_booking_is_not_revived_by_replay(fake: FakeFhir) -> None:
    a = make(fake)
    slot = await first_slot(a)
    ref = await a.book(slot, PATIENT, "k")
    await a.cancel(ref, "c")
    assert await a.find_booking("k") is None
    with pytest.raises(SlotTakenAtHospital):
        await a.book(slot, PATIENT, "k")
    assert len(fake.live_appointments()) == 0


async def test_bearer_token_is_sent(fake: FakeFhir) -> None:
    fake.token = "abc"
    a = make(fake, auth={"type": "bearer", "token": "abc"})
    assert len(await a.list_doctors()) == 2
    bad = make(fake, auth={"type": "bearer", "token": "wrong"})
    with pytest.raises(AdapterRejected):
        await bad.list_doctors()


async def test_client_credentials_fetches_once_and_refreshes_on_401(fake: FakeFhir) -> None:
    fake.token = "unknown-yet"
    fake.token_endpoint_secret = "cs"
    a = make(
        fake,
        auth={
            "type": "client_credentials",
            "token_url": f"https://{fake.host}/oauth/token",
            "client_id": "agent",
            "client_secret": "cs",
            "scope": "system/*.read",
        },
    )
    await a.list_doctors()
    await a.get_slots("P1", DAY, DAY)
    assert fake.issued_tokens == ["tok-1"]
    fake.token = "rotated-server-side"  # server revokes our token
    fake.issued_tokens.clear()
    await a.list_doctors()
    assert fake.issued_tokens == ["tok-1"]  # a new token was fetched after the 401


async def test_server_errors_are_retryable_client_errors_are_not(fake: FakeFhir) -> None:
    a = make(fake)
    fake.down = True
    with pytest.raises(AdapterError) as info:
        await a.list_doctors()
    assert not isinstance(info.value, AdapterRejected)
    fake.fail_status = 0  # connection refused
    with pytest.raises(AdapterError):
        await a.list_doctors()
    fake.fail_status = 400
    with pytest.raises(AdapterRejected):
        await a.list_doctors()


async def test_paging_link_to_another_host_is_refused(fake: FakeFhir) -> None:
    def evil(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "link": [{"relation": "next", "url": "https://evil.test/steal"}],
                "entry": [],
            },
        )

    fake.handle = evil  # type: ignore[method-assign]
    with pytest.raises(AdapterRejected):
        await make(fake, auth={"type": "bearer", "token": "abc"}).list_doctors()


async def test_non_bundle_reply_is_rejected(fake: FakeFhir) -> None:
    fake.handle = lambda r: httpx.Response(200, json={"resourceType": "OperationOutcome"})  # type: ignore[method-assign]
    with pytest.raises(AdapterRejected):
        await make(fake).list_doctors()


def test_config_requires_https_and_complete_auth() -> None:
    with pytest.raises(ValidationError):
        FhirConfig.model_validate({"base_url": "http://hospital.example/fhir"})
    FhirConfig.model_validate({"base_url": "http://localhost:8080/fhir"})
    FhirConfig.model_validate({"base_url": "http://hospital.lan/fhir", "allow_insecure_http": True})
    with pytest.raises(ValidationError):
        FhirConfig.model_validate({"base_url": "https://h/fhir", "auth": {"type": "bearer"}})
    with pytest.raises(ValidationError):
        FhirConfig.model_validate(
            {"base_url": "https://h/fhir", "auth": {"type": "client_credentials"}}
        )
