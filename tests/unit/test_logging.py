"""PII redaction in logs (PRD section 10: hashed patient ids, masked phone numbers)."""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
import structlog

from app.config import get_settings
from app.logging import (
    HASHED_KEYS,
    PHONE_KEYS,
    configure_logging,
    hash_identifier,
    mask_phone,
    redact_pii,
)

RAW_PHONE = "+919800000001"


@pytest.fixture
def structlog_reset() -> Iterator[None]:
    yield
    structlog.reset_defaults()
    get_settings.cache_clear()


def test_mask_phone_keeps_country_hint_and_last_two_digits() -> None:
    assert mask_phone(RAW_PHONE) == "+9198******01"


def test_mask_phone_ignores_formatting_characters() -> None:
    assert mask_phone("+91 98000 00001") == mask_phone(RAW_PHONE)
    assert mask_phone("91-9800-000-001") == mask_phone(RAW_PHONE)


def test_mask_phone_hides_short_values_completely() -> None:
    assert mask_phone("12345") == "***"
    assert mask_phone("") == "***"


def test_mask_phone_never_reveals_the_middle_digits() -> None:
    masked = mask_phone(RAW_PHONE)
    assert "800000" not in masked
    assert masked.count("*") == len(RAW_PHONE) - 1 - 6


def test_hash_identifier_is_deterministic() -> None:
    assert hash_identifier("patient-1") == hash_identifier("patient-1")


def test_hash_identifier_differs_per_input_and_hides_the_input() -> None:
    a, b = hash_identifier("patient-1"), hash_identifier("patient-2")
    assert a != b
    assert a.startswith("h:") and "patient-1" not in a


def test_hash_identifier_accepts_non_string_ids() -> None:
    import uuid

    pid = uuid.uuid4()
    assert hash_identifier(pid) == hash_identifier(str(pid))


@pytest.mark.parametrize("key", sorted(HASHED_KEYS))
def test_redact_pii_hashes_identifier_keys(key: str) -> None:
    event = redact_pii(None, "info", {"event": "x", key: "raw-id"})  # type: ignore[arg-type]
    assert event[key] == hash_identifier("raw-id")
    assert "raw-id" not in json.dumps(event)


@pytest.mark.parametrize("key", sorted(PHONE_KEYS))
def test_redact_pii_masks_phone_keys(key: str) -> None:
    event = redact_pii(None, "info", {"event": "x", key: RAW_PHONE})  # type: ignore[arg-type]
    assert event[key] == mask_phone(RAW_PHONE)
    assert RAW_PHONE not in json.dumps(event)


def test_redact_pii_masks_phone_numbers_embedded_in_event_text() -> None:
    event = redact_pii(  # type: ignore[arg-type]
        None, "info", {"event": f"inbound from {RAW_PHONE} and +91 98000 00002"}
    )
    text = str(event["event"])
    assert "9800000001" not in text and "98000 00002" not in text
    assert text.startswith("inbound from +9198")


def test_redact_pii_leaves_none_values_untouched() -> None:
    event = redact_pii(None, "info", {"event": "x", "patient_id": None, "phone": None})  # type: ignore[arg-type]
    assert event["patient_id"] is None and event["phone"] is None


def test_redact_pii_leaves_unrelated_keys_untouched() -> None:
    event = redact_pii(  # type: ignore[arg-type]
        None, "info", {"event": "booked", "appointment_id": "a-1", "doctor_id": "d-1", "n": 3}
    )
    assert event == {"event": "booked", "appointment_id": "a-1", "doctor_id": "d-1", "n": 3}


def test_configure_logging_installs_redaction_and_json_renderer_outside_dev(
    monkeypatch: pytest.MonkeyPatch, structlog_reset: None
) -> None:
    monkeypatch.setenv("ENV", "test")
    get_settings.cache_clear()
    configure_logging()
    processors = structlog.get_config()["processors"]
    assert redact_pii in processors
    assert isinstance(processors[-1], structlog.processors.JSONRenderer)


def test_configure_logging_uses_console_renderer_in_dev(
    monkeypatch: pytest.MonkeyPatch, structlog_reset: None
) -> None:
    monkeypatch.setenv("ENV", "dev")
    get_settings.cache_clear()
    configure_logging()
    processors = structlog.get_config()["processors"]
    assert redact_pii in processors
    assert isinstance(processors[-1], structlog.dev.ConsoleRenderer)


def test_logged_phone_and_patient_id_are_redacted_end_to_end(
    monkeypatch: pytest.MonkeyPatch, structlog_reset: None, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENV", "test")
    get_settings.cache_clear()
    configure_logging()
    structlog.get_logger("test").info("message_received", phone=RAW_PHONE, patient_id="p-1")
    line = capsys.readouterr().out.strip()
    record = json.loads(line)
    assert record["phone"] == "+9198******01"
    assert record["patient_id"] == hash_identifier("p-1")
    assert RAW_PHONE not in line and "p-1" not in line
