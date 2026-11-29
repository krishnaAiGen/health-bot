"""Builders for WhatsApp webhook bodies: Meta Cloud API JSON and Twilio form posts."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import urlencode

from app.channel.signature import SIGNATURE_HEADER, sign
from app.channel.twilio_signature import TWILIO_SIGNATURE_HEADER, twilio_signature
from tests.helpers import CHANNEL_ID

WA_FROM_A = "919800000001"  # = tests.helpers.PHONE_A without the "+"
APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"


def wamid() -> str:
    return f"wamid.{uuid.uuid4().hex}"


def text_message(text: str, *, id: str | None = None, sender: str = WA_FROM_A) -> dict[str, Any]:
    return {
        "from": sender,
        "id": id or wamid(),
        "timestamp": "1764410460",
        "type": "text",
        "text": {"body": text},
    }


def button_reply(
    payload: str, *, title: str = "Confirm", id: str | None = None, sender: str = WA_FROM_A
) -> dict[str, Any]:
    return {
        "from": sender,
        "id": id or wamid(),
        "timestamp": "1764410460",
        "type": "interactive",
        "interactive": {"type": "button_reply", "button_reply": {"id": payload, "title": title}},
    }


def list_reply(
    payload: str, *, title: str, description: str = "", sender: str = WA_FROM_A
) -> dict[str, Any]:
    return {
        "from": sender,
        "id": wamid(),
        "timestamp": "1764410460",
        "type": "interactive",
        "interactive": {
            "type": "list_reply",
            "list_reply": {"id": payload, "title": title, "description": description},
        },
    }


def media_message(kind: str, *, sender: str = WA_FROM_A) -> dict[str, Any]:
    item: dict[str, Any] = {"from": sender, "id": wamid(), "timestamp": "1764410460", "type": kind}
    if kind == "location":
        item["location"] = {"latitude": 19.07, "longitude": 72.87}
    else:
        item[kind] = {"id": "media-1", "mime_type": "application/octet-stream"}
    return item


def status(
    wa_message_id: str,
    value: str,
    *,
    recipient: str = WA_FROM_A,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": wa_message_id,
        "status": value,
        "timestamp": "1764410470",
        "recipient_id": recipient,
    }
    if errors:
        item["errors"] = errors
    return item


def envelope(
    messages: list[dict[str, Any]] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    *,
    channel_id: str = CHANNEL_ID,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "912200000001", "phone_number_id": channel_id},
    }
    if messages:
        value["messages"] = messages
        value["contacts"] = [{"profile": {"name": "Asha"}, "wa_id": messages[0]["from"]}]
    if statuses:
        value["statuses"] = statuses
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA-1", "changes": [{"field": "messages", "value": value}]}],
    }


def signed(body: dict[str, Any], secret: str = APP_SECRET) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode()
    return raw, {SIGNATURE_HEADER: sign(raw, secret), "Content-Type": "application/json"}


# --------------------------------------------------------------------------- Twilio

TWILIO_SENDER = "+14155238886"  # our WhatsApp sender = channels.id for Twilio
TWILIO_AUTH_TOKEN = "test-twilio-auth-token"
TWILIO_ACCOUNT_SID = "AC00000000000000000000000000000000"
TWILIO_WEBHOOK_URL = "https://hospital-test.ngrok-free.app/webhooks/whatsapp"
PATIENT_A = "+919800000001"  # = tests.helpers.PHONE_A


def message_sid() -> str:
    return "SM" + uuid.uuid4().hex


def twilio_text(body: str, *, sid: str | None = None, sender: str = PATIENT_A) -> dict[str, str]:
    sid = sid or message_sid()
    return {
        "SmsMessageSid": sid,
        "NumMedia": "0",
        "ProfileName": "Asha",
        "MessageType": "text",
        "SmsSid": sid,
        "WaId": sender.lstrip("+"),
        "SmsStatus": "received",
        "Body": body,
        "To": f"whatsapp:{TWILIO_SENDER}",
        "NumSegments": "1",
        "ReferralNumMedia": "0",
        "MessageSid": sid,
        "AccountSid": TWILIO_ACCOUNT_SID,
        "From": f"whatsapp:{sender}",
        "ApiVersion": "2010-04-01",
    }


def twilio_button(
    payload: str, *, text: str = "Confirm", sender: str = PATIENT_A
) -> dict[str, str]:
    form = twilio_text(text, sender=sender)
    form.update(
        {
            "MessageType": "button",
            "ButtonPayload": payload,
            "ButtonText": text,
            "ButtonType": "quick_reply",
        }
    )
    return form


def twilio_media(content_type: str = "image/jpeg", *, sender: str = PATIENT_A) -> dict[str, str]:
    form = twilio_text("", sender=sender)
    form.update(
        {
            "MessageType": content_type.split("/")[0],
            "NumMedia": "1",
            "MediaContentType0": content_type,
            "MediaUrl0": "https://api.twilio.com/media/ME1",
        }
    )
    return form


def twilio_status(sid: str, value: str, *, to: str = PATIENT_A, **extra: str) -> dict[str, str]:
    return {
        "MessageSid": sid,
        "SmsSid": sid,
        "MessageStatus": value,
        "SmsStatus": value,
        "From": f"whatsapp:{TWILIO_SENDER}",
        "To": f"whatsapp:{to}",
        "AccountSid": TWILIO_ACCOUNT_SID,
        "ApiVersion": "2010-04-01",
        "ChannelPrefix": "whatsapp",
        **extra,
    }


def twilio_signed(
    form: dict[str, str], *, url: str = TWILIO_WEBHOOK_URL, token: str = TWILIO_AUTH_TOKEN
) -> tuple[bytes, dict[str, str]]:
    return urlencode(form).encode(), {
        TWILIO_SIGNATURE_HEADER: twilio_signature(url, form.items(), token),
        "Content-Type": "application/x-www-form-urlencoded",
    }
