"""Twilio webhook (default provider): signature, TwiML ack, dedupe, rate limit, enqueue,
status callbacks -> message_log. Real Redis and Postgres (testcontainers); no network."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel.message_log import MessageLogger
from app.channel.models import MessageLog
from app.channel.queue import RedisStreamQueue, partition_for
from app.channel.twilio_signature import TWILIO_SIGNATURE_HEADER
from app.channel.webhook import EMPTY_TWIML, rate_key, seen_key
from app.config import Settings, get_settings
from app.main import create_app
from tests.wa_payloads import (
    PATIENT_A,
    TWILIO_ACCOUNT_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_SENDER,
    TWILIO_WEBHOOK_URL,
    twilio_button,
    twilio_media,
    twilio_signed,
    twilio_status,
    twilio_text,
)


def twilio_env(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    monkeypatch.setenv("WA_PROVIDER", "twilio")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", TWILIO_ACCOUNT_SID)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TWILIO_AUTH_TOKEN)
    monkeypatch.setenv("TWILIO_WEBHOOK_URL", TWILIO_WEBHOOK_URL)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


@pytest.fixture
async def client(
    app_runtime: None,
    redis_client: Redis,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    twilio_env(monkeypatch, WA_RATE_LIMIT_PER_MIN="3")
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def post(client: httpx.AsyncClient, form: dict[str, str], **kw: Any) -> httpx.Response:
    body, headers = twilio_signed(form, **kw)
    return await client.post("/webhooks/whatsapp", content=body, headers=headers)


async def queued(redis: Redis) -> list[dict[str, Any]]:
    q = RedisStreamQueue(redis, get_settings())
    out = []
    for p in range(q.partitions):
        for _id, fields in await redis.xrange(q.stream(p)):
            out.append(fields)
    return out


async def test_valid_message_is_acked_with_empty_twiml_and_queued(
    client: httpx.AsyncClient, redis_client: Redis
) -> None:
    form = twilio_text("book a cardiologist", sid="SMa1")
    resp = await post(client, form)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/xml")
    assert resp.text == EMPTY_TWIML
    entries = await queued(redis_client)
    assert len(entries) == 1
    assert '"message_id":"SMa1"' in entries[0]["msg"]
    assert f'"phone":"{PATIENT_A}"' in entries[0]["msg"]
    assert f'"channel_id":"{TWILIO_SENDER}"' in entries[0]["msg"]
    # routed to the phone's partition
    q = RedisStreamQueue(redis_client, get_settings())
    assert await redis_client.xlen(q.stream(partition_for(PATIENT_A, q.partitions))) == 1
    assert await redis_client.ttl(seen_key("SMa1")) > 23 * 3600


async def test_bad_or_missing_signature_is_403_and_nothing_queued(
    client: httpx.AsyncClient, redis_client: Redis
) -> None:
    form = twilio_text("hi")
    assert (await post(client, form, token="wrong-token")).status_code == 403
    # signed for a different URL (e.g. request.url behind the proxy)
    assert (await post(client, form, url="http://test/webhooks/whatsapp")).status_code == 403
    body, headers = twilio_signed(form)
    tampered = body.replace(b"hi", b"ho")
    r = await client.post("/webhooks/whatsapp", content=tampered, headers=headers)
    assert r.status_code == 403
    del headers[TWILIO_SIGNATURE_HEADER]
    assert (
        await client.post("/webhooks/whatsapp", content=body, headers=headers)
    ).status_code == 403
    assert await queued(redis_client) == []


async def test_unconfigured_token_fails_closed(
    client: httpx.AsyncClient, redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "")
    get_settings.cache_clear()
    form = twilio_text("hi")
    assert (await post(client, form, token="")).status_code == 403
    assert await queued(redis_client) == []


async def test_duplicate_message_sid_is_queued_once(
    client: httpx.AsyncClient, redis_client: Redis
) -> None:
    form = twilio_text("hi", sid="SMdup")
    for _ in range(3):
        assert (await post(client, form)).status_code == 200
    assert len(await queued(redis_client)) == 1


async def test_rate_limit_drops_messages_over_the_limit(
    client: httpx.AsyncClient, redis_client: Redis
) -> None:
    for i in range(5):  # limit is 3/min in this fixture
        assert (await post(client, twilio_text(f"msg {i}"))).status_code == 200
    entries = await queued(redis_client)
    assert len(entries) == 3
    assert all("msg 3" not in e["msg"] and "msg 4" not in e["msg"] for e in entries)
    assert 0 < await redis_client.ttl(rate_key(PATIENT_A)) <= 60
    # another patient is unaffected
    assert (await post(client, twilio_text("hello", sender="+919800000002"))).status_code == 200
    assert len(await queued(redis_client)) == 4


async def test_button_tap_and_media_are_queued_normalized(
    client: httpx.AsyncClient, redis_client: Redis
) -> None:
    await post(client, twilio_button("CONFIRM:abc"))
    await post(client, twilio_media("audio/ogg"))
    msgs = [e["msg"] for e in await queued(redis_client)]
    assert any('"type":"button"' in m and '"payload":"CONFIRM:abc"' in m for m in msgs)
    assert any('"type":"unsupported"' in m for m in msgs)


async def test_status_callbacks_update_message_log(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    log = MessageLogger(sessions)
    await log.log(
        channel_id=TWILIO_SENDER,
        phone=PATIENT_A,
        direction="outbound",
        type="text",
        body={"text": "Booked"},
        wa_message_id="SMout1",
    )

    async def row(sid: str) -> MessageLog:
        async with sessions() as s:
            r = await s.scalar(select(MessageLog).where(MessageLog.wa_message_id == sid))
        assert r is not None
        return r

    for value in ("sent", "delivered", "read"):
        assert (await post(client, twilio_status("SMout1", value))).status_code == 200
        assert (await row("SMout1")).status == value
    # out of order: a late "delivered" never moves "read" back
    await post(client, twilio_status("SMout1", "delivered"))
    assert (await row("SMout1")).status == "read"
    assert await queued(redis_client) == []  # statuses are not messages


async def test_failed_status_records_error_and_early_status_fills_in_later(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    form = twilio_status("SMout2", "undelivered", ErrorCode="63016", ErrorMessage="window")
    await post(client, form)  # callback arrives before our outbound row is written
    log = MessageLogger(sessions)
    await log.log(
        channel_id=TWILIO_SENDER,
        phone=PATIENT_A,
        direction="outbound",
        type="text",
        body={"text": "Reminder"},
        wa_message_id="SMout2",
    )
    async with sessions() as s:
        rows = list(await s.scalars(select(MessageLog).where(MessageLog.wa_message_id == "SMout2")))
    assert len(rows) == 1
    (r,) = rows
    assert r.status == "failed" and r.type == "text"
    assert r.body == {"text": "Reminder", "errors": [{"code": 63016, "message": "window"}]}


async def test_settings_fail_closed_in_prod_without_twilio_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("ENV", "TWILIO_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    kw: dict[str, Any] = {
        "env": "prod",
        "jwt_secret": "a-real-secret",
        "encryption_key": "a-real-key",
        "_env_file": None,
    }
    with pytest.raises(ValueError, match="TWILIO_AUTH_TOKEN"):
        Settings(wa_provider="twilio", twilio_account_sid=TWILIO_ACCOUNT_SID, **kw)
    ok = Settings(wa_provider="twilio", twilio_auth_token=TWILIO_AUTH_TOKEN, **kw)
    assert "TWILIO_WEBHOOK_URL must be set" in ok.channel_config_problems()
