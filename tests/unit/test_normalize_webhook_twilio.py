"""Twilio form payload -> InboundMessage / StatusUpdate."""

from __future__ import annotations

import pytest

from app.channel.normalize import InboundMessage, parse_twilio_form, twilio_address
from tests.wa_payloads import (
    PATIENT_A,
    TWILIO_SENDER,
    twilio_button,
    twilio_media,
    twilio_status,
    twilio_text,
)


def one(form: dict[str, str]) -> InboundMessage:
    batch = parse_twilio_form(form)
    assert len(batch.messages) == 1 and not batch.statuses
    return batch.messages[0]


def test_text_message() -> None:
    msg = one(twilio_text("book dr sharma tomorrow", sid="SM111"))
    assert msg.message_id == "SM111"
    assert msg.phone == PATIENT_A
    assert msg.channel_id == TWILIO_SENDER
    assert msg.type == "text" and msg.text == "book dr sharma tomorrow" and msg.payload is None
    assert msg.thread_id == f"{TWILIO_SENDER}:{PATIENT_A}"


def test_quick_reply_tap_carries_button_payload() -> None:
    msg = one(twilio_button("CONFIRM:0196f2c0-0000-7000-8000-000000000000", text="Confirm"))
    assert msg.type == "button"
    assert msg.payload == "CONFIRM:0196f2c0-0000-7000-8000-000000000000"
    assert msg.text is None


def test_list_picker_reply() -> None:
    form = twilio_text("Tue 5:00 PM")
    form.update({"MessageType": "interactive", "ListId": "SLOT:abc", "ListTitle": "Tue 5:00 PM"})
    msg = one(form)
    assert msg.type == "list_reply" and msg.payload == "SLOT:abc" and msg.text == "Tue 5:00 PM"


@pytest.mark.parametrize("ctype", ["image/jpeg", "audio/ogg", "application/pdf", "video/mp4"])
def test_media_is_unsupported(ctype: str) -> None:
    msg = one(twilio_media(ctype))
    assert msg.type == "unsupported" and msg.text is None


def test_media_with_caption_is_still_unsupported() -> None:
    form = twilio_media("image/jpeg")
    form["Body"] = "my report"
    assert one(form).type == "unsupported"


def test_location_and_empty_body_are_unsupported() -> None:
    loc = twilio_text("")
    loc.update({"MessageType": "location", "Latitude": "19.07", "Longitude": "72.87"})
    assert one(loc).type == "unsupported"
    assert one(twilio_text("   ")).type == "unsupported"


def test_status_callbacks() -> None:
    for value, mapped in [
        ("sent", "sent"),
        ("delivered", "delivered"),
        ("read", "read"),
        ("failed", "failed"),
        ("undelivered", "failed"),
    ]:
        batch = parse_twilio_form(twilio_status("SM9", value))
        assert not batch.messages
        (st,) = batch.statuses
        assert (st.wa_message_id, st.status) == ("SM9", mapped)
        assert st.phone == PATIENT_A and st.channel_id == TWILIO_SENDER


def test_failed_status_keeps_error_code() -> None:
    form = twilio_status("SM9", "undelivered", ErrorCode="63016", ErrorMessage="outside window")
    (st,) = parse_twilio_form(form).statuses
    assert st.errors == [{"code": 63016, "message": "outside window"}]


@pytest.mark.parametrize("value", ["queued", "accepted", "sending", "scheduled", "canceled"])
def test_pre_send_statuses_are_ignored(value: str) -> None:
    batch = parse_twilio_form(twilio_status("SM9", value))
    assert batch.messages == [] and batch.statuses == []


def test_missing_sid_or_addresses_parse_to_nothing() -> None:
    form = twilio_text("hi")
    del form["MessageSid"], form["SmsSid"]
    assert parse_twilio_form(form).messages == []
    form = twilio_text("hi")
    form["From"] = "whatsapp:"
    assert parse_twilio_form(form).messages == []
    assert parse_twilio_form({}).messages == []


def test_twilio_address() -> None:
    assert twilio_address("whatsapp:+919800000001") == "+919800000001"
    assert twilio_address("WhatsApp:+14155238886") == "+14155238886"
    assert twilio_address("+14155238886") == "+14155238886"
    assert twilio_address(None) == ""
