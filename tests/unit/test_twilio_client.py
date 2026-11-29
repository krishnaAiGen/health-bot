"""Twilio REST client over httpx.MockTransport (no network): form fields, ContentVariables,
template mapping, retries, 24 h window, no token leak; plus the Content setup command."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.channel.twilio_client import (
    TemplateNotConfigured,
    TwilioWhatsAppClient,
    button_variables,
    content_payload,
)
from app.channel.twilio_setup import create_button_templates
from app.channel.whatsapp_client import OutsideSessionWindow, WhatsAppError, WhatsAppSendError
from app.config import Settings
from app.db import utcnow

SID = "AC00000000000000000000000000000000"
TOKEN = "twilio-super-secret-token"
SENDER = "+14155238886"
TO = "+919800000001"
URL = f"https://api.twilio.test/2010-04-01/Accounts/{SID}/Messages.json"


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "twilio_account_sid": SID,
        "twilio_auth_token": SecretStr(TOKEN),
        "twilio_api_base_url": "https://api.twilio.test",
        "twilio_content_base_url": "https://content.twilio.test",
        "twilio_webhook_url": "https://hospital.ngrok.test/webhooks/whatsapp",
        "twilio_content_sid_buttons1": "HXb1",
        "twilio_content_sid_buttons2": "HXb2",
        "twilio_content_sid_buttons3": "HXb3",
        "twilio_template_sids": {"appointment_reminder": "HXrem", "waitlist_offer:hi": "HXoffhi"},
        "wa_send_backoff_s": 0.5,
    }
    return Settings(_env_file=None, **(base | kw))  # type: ignore[call-arg]


def created(sid: str = "SMok") -> httpx.Response:
    return httpx.Response(201, json={"sid": sid, "status": "queued"})


class Recorder:
    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)

    def forms(self) -> list[dict[str, str]]:
        return [{k: v[0] for k, v in parse_qs(r.content.decode()).items()} for r in self.requests]


def client(rec: Recorder, *, last_inbound: Any = None, **kw: Any) -> TwilioWhatsAppClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(rec.handler))
    return TwilioWhatsAppClient(
        settings(**kw), http=http, last_inbound=last_inbound, sleep=rec.sleep
    )


async def test_send_text_form_fields_basic_auth_and_sid() -> None:
    rec = Recorder(created("SM1"))
    assert await client(rec).send_text(SENDER, TO, "Hello Asha") == "SM1"
    (req,) = rec.requests
    assert req.method == "POST" and str(req.url) == URL
    assert req.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert (
        req.headers["Authorization"]
        == "Basic " + base64.b64encode(f"{SID}:{TOKEN}".encode()).decode()
    )
    assert rec.forms() == [
        {
            "From": "whatsapp:+14155238886",
            "To": "whatsapp:+919800000001",
            "Body": "Hello Asha",
            "StatusCallback": "https://hospital.ngrok.test/webhooks/whatsapp",
        }
    ]


async def test_non_number_channel_falls_back_to_configured_sender() -> None:
    rec = Recorder(created())
    await client(rec, twilio_whatsapp_from="+14150000000").send_text("100000000000001", TO, "hi")
    assert rec.forms()[0]["From"] == "whatsapp:+14150000000"
    with pytest.raises(ValueError, match="TWILIO_WHATSAPP_FROM"):
        await client(Recorder(created())).send_text("100000000000001", TO, "hi")


async def test_quick_reply_buttons_use_content_sid_and_variables() -> None:
    rec = Recorder(created("SMbtn"))
    buttons = [("CONFIRM:0196f2c0", "Confirm"), ("CHANGE:0196f2c0", "Change the booking please")]
    assert await client(rec).send_buttons(SENDER, TO, "Book Dr Sharma at 5 pm?", buttons) == "SMbtn"
    form = rec.forms()[0]
    assert form["ContentSid"] == "HXb2" and "Body" not in form
    assert json.loads(form["ContentVariables"]) == {
        "1": "Book Dr Sharma at 5 pm?",
        "2": "CONFIRM:0196f2c0",
        "3": "Confirm",
        "4": "CHANGE:0196f2c0",
        "5": "Change the booking …",
    }


async def test_button_counts_pick_their_template() -> None:
    rec = Recorder(created())
    wa = client(rec)
    await wa.send_buttons(SENDER, TO, "b", [("A", "a")])
    await wa.send_buttons(SENDER, TO, "b", [("A", "a"), ("B", "b"), ("C", "c")])
    assert [f["ContentSid"] for f in rec.forms()] == ["HXb1", "HXb3"]
    assert json.loads(rec.forms()[1]["ContentVariables"])["6"] == "C"


def test_button_limits() -> None:
    with pytest.raises(ValueError, match="1-3"):
        button_variables("b", [(f"P{i}", "t") for i in range(4)])
    with pytest.raises(ValueError, match="1-3"):
        button_variables("b", [])
    with pytest.raises(ValueError, match="128"):
        button_variables("b", [("X" * 129, "t")])


async def test_unconfigured_button_template_is_a_clear_error() -> None:
    rec = Recorder(created())
    with pytest.raises(TemplateNotConfigured, match="BUTTONS2"):
        await client(rec, twilio_content_sid_buttons2="").send_buttons(
            SENDER, TO, "b", [("A", "a"), ("B", "b")]
        )
    assert rec.requests == []


async def test_template_maps_name_to_content_sid_with_variables() -> None:
    rec = Recorder(created("SMtpl"))
    wa = client(rec)
    sid = await wa.send_template(
        SENDER, TO, "appointment_reminder", "en", ["Asha", "Dr. Sharma"], ["REMINDER_OK:1"]
    )
    assert sid == "SMtpl"
    form = rec.forms()[0]
    assert form["ContentSid"] == "HXrem"
    assert json.loads(form["ContentVariables"]) == {
        "1": "Asha",
        "2": "Dr. Sharma",
        "3": "REMINDER_OK:1",
    }
    await wa.send_template(SENDER, TO, "waitlist_offer", "hi", [])
    assert rec.forms()[1] == {
        "From": "whatsapp:+14155238886",
        "To": "whatsapp:+919800000001",
        "ContentSid": "HXoffhi",
        "StatusCallback": "https://hospital.ngrok.test/webhooks/whatsapp",
    }
    with pytest.raises(TemplateNotConfigured, match="follow_up_due"):
        await wa.send_template(SENDER, TO, "follow_up_due", "en", [])


async def test_429_is_retried_with_retry_after() -> None:
    rec = Recorder(
        httpx.Response(429, headers={"Retry-After": "2"}, json={"code": 20429, "message": "Too"}),
        created("SMafter"),
    )
    assert await client(rec).send_text(SENDER, TO, "hi") == "SMafter"
    assert len(rec.requests) == 2 and len(rec.sleeps) == 1 and 2.0 <= rec.sleeps[0] <= 2.5


async def test_5xx_backoff_then_gives_up_and_4xx_is_final() -> None:
    rec = Recorder(httpx.Response(503, json={"code": 20500, "message": "Internal"}))
    with pytest.raises(WhatsAppSendError) as err:
        await client(rec, wa_send_max_attempts=3).send_text(SENDER, TO, "hi")
    assert err.value.status == 503 and len(rec.requests) == 3
    for got, base in zip(rec.sleeps, [0.5, 1.0], strict=True):
        assert base <= got <= base * 1.25

    rec = Recorder(httpx.Response(400, json={"code": 63016, "message": "Outside window"}))
    with pytest.raises(WhatsAppSendError) as err:
        await client(rec).send_text(SENDER, TO, "hi")
    assert len(rec.requests) == 1 and err.value.code == 63016


async def test_token_never_logged_or_in_errors(capsys: pytest.CaptureFixture[str]) -> None:
    rec = Recorder(httpx.Response(500, json={"message": "boom"}))
    with capture_logs() as logs, pytest.raises(WhatsAppSendError) as err:
        await client(rec, wa_send_max_attempts=2).send_text(SENDER, TO, "hi")
    # loggers may already be cached by configure_logging (then output goes to stdout)
    emitted = json.dumps(logs, default=str) + capsys.readouterr().out
    assert "wa_send_failed" in emitted
    assert TOKEN not in emitted
    assert TOKEN not in str(err.value)


def test_client_requires_credentials() -> None:
    with pytest.raises(WhatsAppError, match="TWILIO_AUTH_TOKEN"):
        TwilioWhatsAppClient(settings(twilio_auth_token=SecretStr("")))


async def test_session_window_blocks_free_form_not_templates() -> None:
    last: dict[str, datetime | None] = {"at": utcnow() - timedelta(hours=25)}

    async def last_inbound(phone: str) -> datetime | None:
        return last["at"]

    rec = Recorder(created())
    wa = client(rec, last_inbound=last_inbound)
    with pytest.raises(OutsideSessionWindow):
        await wa.send_text(SENDER, TO, "hi")
    with pytest.raises(OutsideSessionWindow):
        await wa.send_buttons(SENDER, TO, "b", [("A", "a")])
    await wa.send_template(SENDER, TO, "appointment_reminder", "en", ["Asha"])
    last["at"] = utcnow() - timedelta(minutes=5)
    await wa.send_text(SENDER, TO, "hi")
    assert len(rec.requests) == 2


def test_content_payload_is_all_variables() -> None:
    body = content_payload(2)
    qr = body["types"]["twilio/quick-reply"]
    assert qr == {
        "body": "{{1}}",
        "actions": [{"id": "{{2}}", "title": "{{3}}"}, {"id": "{{4}}", "title": "{{5}}"}],
    }
    assert set(body["variables"]) == {"1", "2", "3", "4", "5"}
    assert body["types"]["twilio/text"] == {"body": "{{1}}"}


async def test_setup_creates_three_templates() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://content.twilio.test/v1/Content"
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={"sid": f"HX{len(seen)}"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sids = await create_button_templates(settings(), http=http)
    assert sids == {1: "HX1", 2: "HX2", 3: "HX3"}
    assert [len(b["types"]["twilio/quick-reply"]["actions"]) for b in seen] == [1, 2, 3]
