from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.appointments.service import decode_slot_id, encode_slot_id
from app.errors import SlotUnavailable, ValidationFailed
from app.patients.service import normalize_phone, normalize_relation


def test_slot_id_round_trips() -> None:
    doc = uuid.uuid4()
    start = datetime(2026, 12, 2, 11, 30, tzinfo=UTC)
    assert decode_slot_id(encode_slot_id(doc, start)) == (doc, start)


@pytest.mark.parametrize("bad", ["", "nope", "abc-123", f"{uuid.uuid4().hex}-x"])
def test_bad_slot_id_is_a_user_safe_validation_error(bad: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        decode_slot_id(bad)
    assert "slot" in exc.value.user_message


def test_domain_error_default_and_override_messages() -> None:
    assert SlotUnavailable().user_message == "That slot was just taken."
    assert SlotUnavailable("x").user_message == "x"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("+91 98000 00001", "+919800000001"), ("919800000001", "+919800000001")],
)
def test_normalize_phone(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


def test_normalize_phone_rejects_garbage() -> None:
    with pytest.raises(ValidationFailed):
        normalize_phone("12")


@pytest.mark.parametrize(
    ("text", "rel"),
    [("my mother", "mother"), ("for mom", "mother"), ("my husband", "spouse"), ("Ravi", None)],
)
def test_normalize_relation(text: str, rel: str | None) -> None:
    assert normalize_relation(text) == rel
