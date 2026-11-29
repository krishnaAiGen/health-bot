"""GenericRestAdapter against a fake home-grown hospital API (httpx.MockTransport)."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest

from app.integrations.base import AdapterError, AdapterRejected, PatientDTO, SlotTakenAtHospital
from app.integrations.registry import ResilientAdapter
from app.integrations.rest import GenericRestAdapter, RestConfig, json_path
from tests.integration.fake_hospitals import TZ, FakeRest, HostRouter, local

DAY = datetime.now(TZ).date() + timedelta(days=2)
PATIENT = PatientDTO(
    id=uuid.uuid4(), name="Rahul Bose", phone="+919800000002", dob=date(1990, 5, 17)
)


def make(fake: FakeRest, **overrides: Any) -> GenericRestAdapter:
    router = HostRouter()
    router.add(fake.host, fake.handle)
    return GenericRestAdapter(
        RestConfig.model_validate(fake.config(**overrides)),
        timezone="Asia/Kolkata",
        transport=router.transport,
    )


@pytest.fixture
def fake() -> FakeRest:
    f = FakeRest()
    f.add_doctor("ORTHO-7", "Dr. Rohan Mehta")
    f.add_slots("ORTHO-7", [DAY, DAY + timedelta(days=1)])
    f.slots[1]["state"] = "BLOCKED"
    return f


def test_json_path() -> None:
    doc = {"a": {"b": [{"c": 1}, {"c": 2}]}, "x": None}
    assert json_path(doc, "a.b[1].c") == 2
    assert json_path(doc, "$.a.b.0.c") == 1
    assert json_path(doc, "a.missing.c") is None
    assert json_path(doc, "a.b[5]") is None
    assert json_path(doc, "$") is doc and json_path(doc, None) is doc


async def test_list_doctors_field_mapping(fake: FakeRest) -> None:
    [d] = await make(fake).list_doctors()
    assert d.external_id == "ORTHO-7" and d.name == "Dr. Rohan Mehta"
    assert d.specialty == "Orthopaedics" and d.branch == "Andheri" and d.gender == "male"
    assert d.languages == ["en", "hi"]
    assert fake.requests[0].headers["Authorization"] == "Bearer rest-secret"


async def test_get_slots_maps_naive_local_times_and_filters(fake: FakeRest) -> None:
    a = make(fake)
    slots = await a.get_slots("ORTHO-7", DAY, DAY)
    # 09:30 is BLOCKED (not in available_values)
    assert [s.start for s in slots] == [local(DAY, time(9)), local(DAY, time(17))]
    assert slots[0].end - slots[0].start == timedelta(minutes=30)
    req = fake.requests[-1]
    assert req.url.path == "/api/v2/doctors/ORTHO-7/availability"
    assert req.url.params["from"] == DAY.isoformat() and req.url.params["to"] == DAY.isoformat()


async def test_path_values_are_url_encoded(fake: FakeRest) -> None:
    await make(fake).get_slots("../admin?x=1", DAY, DAY)
    raw = fake.requests[-1].url.raw_path
    assert raw.startswith(b"/api/v2/doctors/..%2Fadmin%3Fx%3D1/availability?")


async def test_book_renders_body_and_sends_idempotency_header(fake: FakeRest) -> None:
    a = make(fake)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    ref = await a.book(slot, PATIENT, "act-1")
    assert ref.startswith("BK")
    post = next(r for r in fake.requests if r.method == "POST")
    assert post.headers["X-Request-Key"] == "act-1"
    body = json.loads(post.content)
    assert body["doctor"] == "ORTHO-7"
    assert body["when"] == local(DAY, time(9)).astimezone(TZ).isoformat()
    assert body["patient"] == {"ref": str(PATIENT.id), "name": "Rahul Bose"}
    assert body["note"] == "via whatsapp act-1"
    assert "+9198" not in post.content.decode()  # phone only if the template asks for it


async def test_replayed_book_uses_find_booking(fake: FakeRest) -> None:
    a = make(fake)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    ref = await a.book(slot, PATIENT, "same")
    assert await a.book(slot, PATIENT, "same") == ref
    assert len(fake.bookings) == 1
    assert await a.find_booking("same") == ref
    assert await a.find_booking("nope") is None


async def test_timeout_after_success_is_not_double_booked(fake: FakeRest) -> None:
    inner = make(fake)
    slot = (await inner.get_slots("ORTHO-7", DAY, DAY))[0]
    fake.timeout_after_create = 1
    ref = await ResilientAdapter(inner, backoff_s=0).book(slot, PATIENT, "lost")
    assert list(fake.bookings) == [ref]


async def test_without_find_booking_relies_on_header(fake: FakeRest) -> None:
    fake.honour_idempotency_header = True
    a = make(fake, find_booking=None)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    fake.timeout_after_create = 1
    ref = await ResilientAdapter(a, backoff_s=0).book(slot, PATIENT, "hdr")
    assert list(fake.bookings) == [ref]
    assert await a.find_booking("hdr") is None  # not configured


async def test_slot_taken_maps_409(fake: FakeRest) -> None:
    a = make(fake)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    await a.book(slot, PATIENT, "first")
    with pytest.raises(SlotTakenAtHospital):
        await a.book(slot, PATIENT, "second")


async def test_cancel_idempotent_and_frees_slot(fake: FakeRest) -> None:
    a = make(fake)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    ref = await a.book(slot, PATIENT, "k")
    assert slot.start not in {s.start for s in await a.get_slots("ORTHO-7", DAY, DAY)}
    await a.cancel(ref, "c")
    await a.cancel(ref, "c")
    await a.cancel("BK-unknown", "c")  # 404 counts as done
    assert fake.live_bookings() == []
    assert slot.start in {s.start for s in await a.get_slots("ORTHO-7", DAY, DAY)}
    delete = next(r for r in fake.requests if r.method == "DELETE")
    assert delete.headers["X-Request-Key"] == "c"
    assert await a.find_booking("k") is None  # cancelled bookings are not "found"


async def test_errors(fake: FakeRest) -> None:
    a = make(fake)
    fake.down = True
    with pytest.raises(AdapterError) as info:
        await a.list_doctors()
    assert not isinstance(info.value, AdapterRejected)
    fake.down = False
    bad = make(fake, auth={"type": "bearer", "token": "wrong"})
    with pytest.raises(AdapterRejected):
        await bad.list_doctors()


async def test_missing_ref_and_unknown_placeholder_are_rejected(fake: FakeRest) -> None:
    cfg = fake.config()
    a = make(fake, book={**cfg["book"], "ref": "booking.nothing"}, find_booking=None)
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    with pytest.raises(AdapterRejected, match="ref"):
        await a.book(slot, PATIENT, "k")
    b = make(fake, list_doctors={"path": "/doctors/{nope}"})
    with pytest.raises(AdapterRejected, match="placeholder"):
        await b.list_doctors()


async def test_exact_token_keeps_type(fake: FakeRest) -> None:
    cfg = fake.config()
    body = {**cfg["book"]["body"], "dob": "{patient_dob}", "branch": "{branch}"}
    a = make(fake, book={**cfg["book"], "body": body})
    slot = (await a.get_slots("ORTHO-7", DAY, DAY))[0]
    await a.book(slot, PATIENT, "k")
    sent = json.loads(next(r for r in fake.requests if r.method == "POST").content)
    assert sent["dob"] == "1990-05-17" and sent["branch"] is None
