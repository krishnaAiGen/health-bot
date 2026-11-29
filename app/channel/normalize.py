"""Normalized inbound WhatsApp message (PRD 9.1) and the provider webhook parsers:
`parse_twilio_form` (Twilio, the default provider) and `parse_webhook` (Meta Cloud API).

`parse_webhook` turns one Cloud API webhook body into InboundMessages (text, reply buttons,
list replies, template quick replies; anything else is type "unsupported") and StatusUpdates
(sent / delivered / read / failed). Malformed items are skipped, never raised, so one bad
entry cannot make Meta redeliver a whole batch forever."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, cast

import structlog
from pydantic import BaseModel, Field

from app.db import utcnow

log = structlog.get_logger(__name__)


class InboundMessage(BaseModel):
    message_id: str
    channel_id: str
    phone: str
    type: Literal["text", "button", "list_reply", "unsupported"] = "text"
    text: str | None = None
    payload: str | None = None
    timestamp: datetime = Field(default_factory=utcnow)

    @property
    def thread_id(self) -> str:
        return f"{self.channel_id}:{self.phone}"

    @property
    def display_text(self) -> str:
        """What the patient 'said', for the transcript: typed text or the button they tapped."""
        if self.text:
            return self.text
        if self.payload:
            return f"[tapped {self.payload.split(':', 1)[0].lower()}]"
        return ""


StatusValue = Literal["sent", "delivered", "read", "failed"]
STATUS_VALUES: frozenset[str] = frozenset({"sent", "delivered", "read", "failed"})


class StatusUpdate(BaseModel):
    """A delivery status callback for a message we sent."""

    wa_message_id: str
    channel_id: str
    phone: str
    status: StatusValue
    timestamp: datetime = Field(default_factory=utcnow)
    errors: list[dict[str, Any]] = Field(default_factory=list)


@dataclass
class WebhookBatch:
    messages: list[InboundMessage] = field(default_factory=list)
    statuses: list[StatusUpdate] = field(default_factory=list)


# Message types we ignore entirely (no reply): a reaction emoji is not a request.
IGNORED_TYPES = frozenset({"reaction", "system", "ephemeral"})
MAX_TEXT_CHARS = 4096  # WhatsApp's own limit; anything longer is truncated defensively
MAX_PAYLOAD_CHARS = 256  # Meta caps reply ids at 256 chars


def e164(wa_id: str) -> str:
    """Meta sends `919800000001`; patients are stored as `+919800000001`."""
    digits = "".join(ch for ch in wa_id if ch.isdigit())
    return f"+{digits}" if digits else ""


def _ts(raw: Any) -> datetime:
    try:
        return datetime.fromtimestamp(int(raw), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return utcnow()


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def normalize_message(raw: dict[str, Any], channel_id: str) -> InboundMessage | None:
    """One `value.messages[]` item -> InboundMessage, or None if it is not one we answer."""
    message_id, sender = _str(raw.get("id")), _str(raw.get("from"))
    phone = e164(sender or "")
    if not message_id or not phone:
        return None
    kind = raw.get("type")
    if kind in IGNORED_TYPES:
        return None
    base: dict[str, Any] = {
        "message_id": message_id,
        "channel_id": channel_id,
        "phone": phone,
        "timestamp": _ts(raw.get("timestamp")),
    }
    if kind == "text":
        body = _str(_dict(raw.get("text")).get("body"))
        if body:
            return InboundMessage(type="text", text=body[:MAX_TEXT_CHARS], **base)
    elif kind == "interactive":
        inter = _dict(raw.get("interactive"))
        if inter.get("type") == "button_reply":
            payload = _str(_dict(inter.get("button_reply")).get("id"))
            if payload:
                return InboundMessage(type="button", payload=payload[:MAX_PAYLOAD_CHARS], **base)
        elif inter.get("type") == "list_reply":
            row = _dict(inter.get("list_reply"))
            payload = _str(row.get("id"))
            if payload:
                # The row title is what the patient "said" if the payload is not a known prefix.
                return InboundMessage(
                    type="list_reply",
                    payload=payload[:MAX_PAYLOAD_CHARS],
                    text=_str(row.get("title")),
                    **base,
                )
    elif kind == "button":  # quick-reply button on a template message (reminders, offers)
        button = _dict(raw.get("button"))
        payload = _str(button.get("payload"))
        if payload:
            return InboundMessage(type="button", payload=payload[:MAX_PAYLOAD_CHARS], **base)
        text = _str(button.get("text"))
        if text:
            return InboundMessage(type="text", text=text[:MAX_TEXT_CHARS], **base)
    # audio, image, video, document, sticker, location, contacts, order, unknown, and any
    # text/interactive item missing its content.
    return InboundMessage(type="unsupported", **base)


def normalize_status(raw: dict[str, Any], channel_id: str) -> StatusUpdate | None:
    wa_message_id, status = _str(raw.get("id")), raw.get("status")
    if not wa_message_id or status not in STATUS_VALUES:
        return None
    errors = [
        {k: e[k] for k in ("code", "title", "message") if k in e}
        for e in _list(raw.get("errors"))
        if isinstance(e, dict)
    ]
    return StatusUpdate(
        wa_message_id=wa_message_id,
        channel_id=channel_id,
        phone=e164(_str(raw.get("recipient_id")) or ""),
        status=cast(StatusValue, status),
        timestamp=_ts(raw.get("timestamp")),
        errors=errors,
    )


def parse_webhook(body: Any) -> WebhookBatch:
    """Parse a whole `whatsapp_business_account` webhook body."""
    batch = WebhookBatch()
    if not isinstance(body, dict) or body.get("object") != "whatsapp_business_account":
        return batch
    for entry in _list(body.get("entry")):
        for change in _list(_dict(entry).get("changes")):
            change = _dict(change)
            if change.get("field") != "messages":
                continue
            value = _dict(change.get("value"))
            channel_id = _str(_dict(value.get("metadata")).get("phone_number_id"))
            if not channel_id:
                log.warning("webhook_change_without_phone_number_id")
                continue
            for raw in _list(value.get("messages")):
                msg = normalize_message(raw, channel_id) if isinstance(raw, dict) else None
                if msg is not None:
                    batch.messages.append(msg)
            for raw in _list(value.get("statuses")):
                st = normalize_status(raw, channel_id) if isinstance(raw, dict) else None
                if st is not None:
                    batch.statuses.append(st)
    return batch


# --------------------------------------------------------------------------- Twilio

# Twilio MessageStatus -> our delivery status. queued/accepted/sending/scheduled are
# pre-send states we do not record; undelivered is a failure for our purposes.
TWILIO_STATUS_MAP: dict[str, StatusValue] = {
    "sent": "sent",
    "delivered": "delivered",
    "read": "read",
    "failed": "failed",
    "undelivered": "failed",
}
TWILIO_TEXT_TYPES = frozenset({"text", "button", "interactive"})


def twilio_address(value: str | None) -> str:
    """`whatsapp:+919800000001` -> `+919800000001`."""
    raw = (value or "").strip()
    if raw.lower().startswith("whatsapp:"):
        raw = raw[len("whatsapp:") :]
    return e164(raw)


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def parse_twilio_form(form: dict[str, str]) -> WebhookBatch:
    """One Twilio webhook POST (inbound message or status callback) -> WebhookBatch."""
    batch = WebhookBatch()
    sid = _str(form.get("MessageSid")) or _str(form.get("SmsSid"))
    if not sid:
        return batch
    message_status = (form.get("MessageStatus") or form.get("SmsStatus") or "").lower()
    if message_status and message_status != "received":
        # Status callback for a message we sent: From is our sender, To the patient.
        mapped = TWILIO_STATUS_MAP.get(message_status)
        if mapped is not None:
            errors: list[dict[str, Any]] = []
            if form.get("ErrorCode"):
                errors.append(
                    {"code": _int(form.get("ErrorCode")), "message": form.get("ErrorMessage")}
                )
            batch.statuses.append(
                StatusUpdate(
                    wa_message_id=sid,
                    channel_id=twilio_address(form.get("From")),
                    phone=twilio_address(form.get("To")),
                    status=mapped,
                    errors=errors,
                )
            )
        return batch

    phone, channel_id = twilio_address(form.get("From")), twilio_address(form.get("To"))
    if not phone or not channel_id:
        return batch
    base: dict[str, Any] = {"message_id": sid, "channel_id": channel_id, "phone": phone}
    kind = (form.get("MessageType") or "").lower()
    payload = _str(form.get("ButtonPayload"))
    list_id = _str(form.get("ListId"))
    body = _str((form.get("Body") or "").strip())
    if payload:
        msg = InboundMessage(type="button", payload=payload[:MAX_PAYLOAD_CHARS], **base)
    elif list_id:  # list-picker reply
        title = _str(form.get("ListTitle")) or body
        msg = InboundMessage(
            type="list_reply", payload=list_id[:MAX_PAYLOAD_CHARS], text=title, **base
        )
    elif _int(form.get("NumMedia")) > 0 or (kind and kind not in TWILIO_TEXT_TYPES) or not body:
        # images, audio, documents, stickers, locations (Latitude/Longitude, empty Body) ...
        msg = InboundMessage(type="unsupported", **base)
    else:
        msg = InboundMessage(type="text", text=body[:MAX_TEXT_CHARS], **base)
    batch.messages.append(msg)
    return batch
