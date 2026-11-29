"""Graph API client over httpx.MockTransport: payload shapes, retries, window, no token leak.
No network is used."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.channel.graph_client import GraphWhatsAppClient
from app.channel.whatsapp_client import (
    ListRow,
    ListSection,
    OutsideSessionWindow,
    WhatsAppSendError,
)
from app.config import Settings
from app.db import utcnow

TOKEN = "EAAG-super-secret-token"
CHANNEL = "100000000000001"
TO = "+919800000001"
URL = f"https://graph.example.test/v21.0/{CHANNEL}/messages"


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "wa_access_token": SecretStr(TOKEN),
        "wa_api_version": "v21.0",
        "wa_graph_base_url": "https://graph.example.test",
        "wa_send_backoff_s": 0.5,
    }
    return Settings(_env_file=None, **(base | kw))  # type: ignore[call-arg]


def ok(wamid: str = "wamid.OK") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "messaging_product": "whatsapp",
            "contacts": [{"input": "919800000001", "wa_id": "919800000001"}],
            "messages": [{"id": wamid}],
        },
    )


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

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def client(
    rec: Recorder,
    *,
    last_inbound: Callable[[str], Any] | None = None,
    **kw: Any,
) -> GraphWhatsAppClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(rec.handler))
    return GraphWhatsAppClient(
        settings(**kw), http=http, last_inbound=last_inbound, sleep=rec.sleep
    )


async def test_send_text_posts_to_graph_with_bearer_and_returns_wamid() -> None:
    rec = Recorder(ok("wamid.T1"))
    assert await client(rec).send_text(CHANNEL, TO, "Hello Asha") == "wamid.T1"
    (req,) = rec.requests
    assert req.method == "POST" and str(req.url) == URL
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert rec.bodies() == [
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": "919800000001",
            "type": "text",
            "text": {"body": "Hello Asha", "preview_url": False},
        }
    ]


async def test_buttons_payload_shape_and_limits() -> None:
    rec = Recorder(ok())
    wa = client(rec)
    buttons = [("CONFIRM:1", "Confirm"), ("CHANGE:1", "Change the booking please")]
    await wa.send_buttons(CHANNEL, TO, "Book Dr Sharma at 5 pm?", buttons)
    inter = rec.bodies()[0]["interactive"]
    assert rec.bodies()[0]["type"] == "interactive"
    assert inter["type"] == "button"
    assert inter["body"] == {"text": "Book Dr Sharma at 5 pm?"}
    assert inter["action"]["buttons"] == [
        {"type": "reply", "reply": {"id": "CONFIRM:1", "title": "Confirm"}},
        {"type": "reply", "reply": {"id": "CHANGE:1", "title": "Change the booking …"}},
    ]
    assert all(len(b["reply"]["title"]) <= 20 for b in inter["action"]["buttons"])
    with pytest.raises(ValueError, match="1-3"):
        await wa.send_buttons(CHANNEL, TO, "x", [(f"P{i}", "t") for i in range(4)])
    with pytest.raises(ValueError, match="1-3"):
        await wa.send_buttons(CHANNEL, TO, "x", [])
    assert len(rec.requests) == 1  # invalid sends never hit the network


async def test_list_payload_shape_and_ten_row_limit() -> None:
    rec = Recorder(ok("wamid.L"))
    wa = client(rec)
    sections = [
        ListSection(
            "Tomorrow",
            [
                ListRow("SLOT:1", "Tue 5:00 PM", "Dr. Anil Sharma, Bandra"),
                ListRow("SLOT:2", "6 PM"),
            ],
        )
    ]
    assert await wa.send_list(CHANNEL, TO, "Pick a slot", "See slots", sections) == "wamid.L"
    inter = rec.bodies()[0]["interactive"]
    assert inter["type"] == "list"
    assert inter["action"] == {
        "button": "See slots",
        "sections": [
            {
                "title": "Tomorrow",
                "rows": [
                    {
                        "id": "SLOT:1",
                        "title": "Tue 5:00 PM",
                        "description": "Dr. Anil Sharma, Bandra",
                    },
                    {"id": "SLOT:2", "title": "6 PM"},
                ],
            }
        ],
    }
    too_many = [ListSection("A", [ListRow(f"S{i}", f"{i}") for i in range(6)])] * 2
    with pytest.raises(ValueError, match="1-10"):
        await wa.send_list(CHANNEL, TO, "x", "y", too_many)


async def test_template_payload_with_params_and_quick_reply_buttons() -> None:
    rec = Recorder(ok("wamid.TPL"))
    wamid = await client(rec).send_template(
        CHANNEL,
        TO,
        "appointment_reminder",
        "en",
        ["Asha", "Dr. Anil Sharma", "Tue 5:00 PM"],
        ["REMINDER_OK:1", "REMINDER_CANCEL:1"],
    )
    assert wamid == "wamid.TPL"
    body = rec.bodies()[0]
    assert body["type"] == "template"
    assert body["template"] == {
        "name": "appointment_reminder",
        "language": {"code": "en"},
        "components": [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": "Asha"},
                    {"type": "text", "text": "Dr. Anil Sharma"},
                    {"type": "text", "text": "Tue 5:00 PM"},
                ],
            },
            {
                "type": "button",
                "sub_type": "quick_reply",
                "index": "0",
                "parameters": [{"type": "payload", "payload": "REMINDER_OK:1"}],
            },
            {
                "type": "button",
                "sub_type": "quick_reply",
                "index": "1",
                "parameters": [{"type": "payload", "payload": "REMINDER_CANCEL:1"}],
            },
        ],
    }


async def test_template_without_params_has_no_components() -> None:
    rec = Recorder(ok())
    await client(rec).send_template(CHANNEL, TO, "hello_world", "en_US", [])
    assert rec.bodies()[0]["template"] == {"name": "hello_world", "language": {"code": "en_US"}}


async def test_retries_429_then_succeeds_honouring_retry_after() -> None:
    rec = Recorder(
        httpx.Response(429, headers={"Retry-After": "3"}, json={"error": {"code": 130429}}), ok()
    )
    assert await client(rec).send_text(CHANNEL, TO, "hi") == "wamid.OK"
    assert len(rec.requests) == 2
    assert len(rec.sleeps) == 1 and 3.0 <= rec.sleeps[0] <= 3.0 * 1.25


async def test_retries_5xx_with_exponential_backoff_then_gives_up() -> None:
    rec = Recorder(httpx.Response(503, json={"error": {"code": 2, "type": "OAuthException"}}))
    with pytest.raises(WhatsAppSendError) as err:
        await client(rec, wa_send_max_attempts=4).send_text(CHANNEL, TO, "hi")
    assert err.value.status == 503 and err.value.code == 2
    assert len(rec.requests) == 4
    assert len(rec.sleeps) == 3
    for got, base in zip(rec.sleeps, [0.5, 1.0, 2.0], strict=True):
        assert base <= got <= base * 1.25


async def test_5xx_then_success() -> None:
    rec = Recorder(httpx.Response(500), httpx.Response(502), ok("wamid.3"))
    assert await client(rec).send_text(CHANNEL, TO, "hi") == "wamid.3"
    assert len(rec.requests) == 3


async def test_4xx_is_not_retried() -> None:
    rec = Recorder(
        httpx.Response(
            400,
            json={"error": {"code": 131047, "error_user_title": "Re-engagement message"}},
        )
    )
    with pytest.raises(WhatsAppSendError) as err:
        await client(rec).send_text(CHANNEL, TO, "hi")
    assert len(rec.requests) == 1 and rec.sleeps == []
    assert err.value.code == 131047 and err.value.title == "Re-engagement message"


async def test_connect_errors_are_retried_read_timeouts_are_not() -> None:
    rec = Recorder(httpx.ConnectError("refused"), ok("wamid.C"))
    assert await client(rec).send_text(CHANNEL, TO, "hi") == "wamid.C"
    assert len(rec.requests) == 2

    rec = Recorder(httpx.ReadTimeout("slow"))
    with pytest.raises(httpx.ReadTimeout):
        await client(rec).send_text(CHANNEL, TO, "hi")
    assert len(rec.requests) == 1  # may have been delivered: never resend blindly

    rec = Recorder(httpx.ConnectError("refused"))
    with pytest.raises(WhatsAppSendError):
        await client(rec, wa_send_max_attempts=2).send_text(CHANNEL, TO, "hi")
    assert len(rec.requests) == 2


async def test_success_without_message_id_is_an_error() -> None:
    rec = Recorder(httpx.Response(200, json={"messages": []}))
    with pytest.raises(WhatsAppSendError, match="without message id"):
        await client(rec).send_text(CHANNEL, TO, "hi")


async def test_token_never_appears_in_logs_or_errors(capsys: pytest.CaptureFixture[str]) -> None:
    rec = Recorder(httpx.Response(500, json={"error": {"message": "boom"}}))
    with capture_logs() as logs, pytest.raises(WhatsAppSendError) as err:
        await client(rec, wa_send_max_attempts=2).send_text(CHANNEL, TO, "hi")
    # loggers may already be cached by configure_logging (then output goes to stdout)
    emitted = json.dumps(logs, default=str) + capsys.readouterr().out
    assert "wa_send_failed" in emitted
    assert TOKEN not in emitted
    assert TOKEN not in str(err.value) and TOKEN not in repr(err.value)


async def test_text_validation_and_channel_id_validation() -> None:
    rec = Recorder(ok())
    wa = client(rec)
    with pytest.raises(ValueError, match="split"):
        await wa.send_text(CHANNEL, TO, "x" * 4097)
    with pytest.raises(ValueError, match="phone_number_id"):
        await wa.send_text("../../me", TO, "hi")
    assert rec.requests == []


async def test_24h_window_blocks_free_text_but_not_templates() -> None:
    last: dict[str, datetime | None] = {"at": None}

    async def last_inbound(phone: str) -> datetime | None:
        assert phone == TO
        return last["at"]

    rec = Recorder(ok())
    wa = client(rec, last_inbound=last_inbound)
    with pytest.raises(OutsideSessionWindow):
        await wa.send_text(CHANNEL, TO, "hi")  # never wrote to us
    last["at"] = utcnow() - timedelta(hours=25)
    with pytest.raises(OutsideSessionWindow):
        await wa.send_buttons(CHANNEL, TO, "ok?", [("A", "a")])
    with pytest.raises(OutsideSessionWindow):
        await wa.send_list(CHANNEL, TO, "x", "y", [ListSection("s", [ListRow("r", "r")])])
    assert rec.requests == []
    await wa.send_template(CHANNEL, TO, "appointment_reminder", "en", ["Asha"])
    assert len(rec.requests) == 1
    last["at"] = utcnow() - timedelta(hours=23)
    await wa.send_text(CHANNEL, TO, "hi")
    assert len(rec.requests) == 2
