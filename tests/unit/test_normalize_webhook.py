"""Meta webhook body -> InboundMessage / StatusUpdate (PRD 9.1 normalizer)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.channel.normalize import InboundMessage, e164, parse_webhook
from tests.helpers import CHANNEL_ID, PHONE_A
from tests.wa_payloads import (
    button_reply,
    envelope,
    list_reply,
    media_message,
    status,
    text_message,
)


def one(item: dict[str, Any]) -> InboundMessage:
    batch = parse_webhook(envelope([item]))
    assert len(batch.messages) == 1 and not batch.statuses
    return batch.messages[0]


def test_text_message() -> None:
    msg = one(text_message("book dr sharma tomorrow", id="wamid.T1"))
    assert msg.message_id == "wamid.T1"
    assert msg.channel_id == CHANNEL_ID
    assert msg.phone == PHONE_A
    assert msg.type == "text" and msg.text == "book dr sharma tomorrow" and msg.payload is None
    assert msg.timestamp == datetime.fromtimestamp(1764410460, tz=UTC)
    assert msg.thread_id == f"{CHANNEL_ID}:{PHONE_A}"


def test_button_reply_carries_payload_only() -> None:
    msg = one(button_reply("CONFIRM:0196f2c0-0000-7000-8000-000000000000"))
    assert msg.type == "button"
    assert msg.payload == "CONFIRM:0196f2c0-0000-7000-8000-000000000000"
    assert msg.text is None
    assert msg.display_text == "[tapped confirm]"


def test_list_reply_carries_payload_and_row_title() -> None:
    msg = one(list_reply("SLOT:abc", title="Tue 5:00 PM"))
    assert msg.type == "list_reply" and msg.payload == "SLOT:abc" and msg.text == "Tue 5:00 PM"


def test_template_quick_reply_button() -> None:
    item = {
        "from": "919800000001",
        "id": "wamid.B1",
        "timestamp": "1764410460",
        "type": "button",
        "button": {"payload": "OFFER_ACCEPT:42", "text": "Accept"},
    }
    msg = one(item)
    assert msg.type == "button" and msg.payload == "OFFER_ACCEPT:42"


@pytest.mark.parametrize(
    "kind", ["audio", "image", "video", "document", "sticker", "location", "contacts"]
)
def test_media_and_other_types_are_unsupported(kind: str) -> None:
    msg = one(media_message(kind))
    assert msg.type == "unsupported" and msg.text is None and msg.payload is None


def test_unknown_type_and_empty_text_are_unsupported() -> None:
    assert one({**text_message("x"), "type": "unsupported", "errors": [{}]}).type == "unsupported"
    assert one({**text_message("x"), "text": {"body": ""}}).type == "unsupported"


def test_reactions_are_ignored() -> None:
    item = {
        "from": "919800000001",
        "id": "wamid.R",
        "timestamp": "1",
        "type": "reaction",
        "reaction": {"message_id": "wamid.X", "emoji": "\U0001f44d"},
    }
    assert parse_webhook(envelope([item])).messages == []


def test_items_without_id_or_sender_are_skipped() -> None:
    no_id = text_message("hi")
    del no_id["id"]
    no_from = text_message("hi")
    del no_from["from"]
    assert parse_webhook(envelope([no_id, no_from, "junk"])).messages == []  # type: ignore[list-item]


def test_long_text_is_truncated_and_bad_timestamp_defaults_to_now() -> None:
    msg = one({**text_message("a" * 5000), "timestamp": "not-a-number"})
    assert len(msg.text or "") == 4096
    assert msg.timestamp.tzinfo is not None


def test_status_callbacks() -> None:
    errors = [{"code": 131047, "title": "Re-engagement message", "message": "more", "href": "x"}]
    batch = parse_webhook(
        envelope(
            statuses=[
                status("wamid.S1", "sent"),
                status("wamid.S1", "delivered"),
                status("wamid.S1", "read"),
                status("wamid.S2", "failed", errors=errors),
                status("wamid.S3", "deleted"),  # not a delivery status: ignored
            ]
        )
    )
    assert [(s.wa_message_id, s.status) for s in batch.statuses] == [
        ("wamid.S1", "sent"),
        ("wamid.S1", "delivered"),
        ("wamid.S1", "read"),
        ("wamid.S2", "failed"),
    ]
    failed = batch.statuses[-1]
    assert failed.phone == PHONE_A and failed.channel_id == CHANNEL_ID
    assert failed.errors == [{"code": 131047, "title": "Re-engagement message", "message": "more"}]


def test_messages_and_statuses_in_one_body_and_several_entries() -> None:
    body = envelope([text_message("hi")], [status("wamid.S1", "read")])
    other = envelope([text_message("hello")], channel_id="100000000000999")
    body["entry"] += other["entry"]
    batch = parse_webhook(body)
    assert [m.channel_id for m in batch.messages] == [CHANNEL_ID, "100000000000999"]
    assert len(batch.statuses) == 1


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"object": "page", "entry": []},
        {"object": "whatsapp_business_account"},
        {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "x"}]}]},
        {"object": "whatsapp_business_account", "entry": ["bad", {"changes": "bad"}]},
        {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {"messages": [{}]}}]}],
        },
    ],
)
def test_malformed_bodies_parse_to_nothing(body: Any) -> None:
    batch = parse_webhook(body)
    assert batch.messages == [] and batch.statuses == []


def test_e164() -> None:
    assert e164("919800000001") == "+919800000001"
    assert e164("+91 98000-00001") == "+919800000001"
    assert e164("") == ""
