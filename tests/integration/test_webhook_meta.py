"""Meta Cloud API webhook (alternate provider, WA_PROVIDER=meta): GET handshake, 401 on
bad signature, dedupe, statuses."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel.message_log import MessageLogger
from app.channel.models import MessageLog
from app.channel.queue import RedisStreamQueue
from app.config import get_settings
from app.main import create_app
from tests.helpers import CHANNEL_ID, PHONE_A
from tests.wa_payloads import (
    APP_SECRET,
    VERIFY_TOKEN,
    envelope,
    signed,
    status,
    text_message,
)


@pytest.fixture
async def client(
    app_runtime: None,
    redis_client: Redis,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("WA_PROVIDER", "meta")
    monkeypatch.setenv("WA_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("WA_VERIFY_TOKEN", VERIFY_TOKEN)
    get_settings.cache_clear()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def total_queued(redis: Redis) -> int:
    q = RedisStreamQueue(redis, get_settings())
    return sum([await redis.xlen(q.stream(p)) for p in range(q.partitions)])


async def test_verify_handshake(client: httpx.AsyncClient) -> None:
    params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "42abc"}
    r = await client.get("/webhooks/whatsapp", params=params)
    assert r.status_code == 200 and r.text == "42abc"
    r = await client.get("/webhooks/whatsapp", params={**params, "hub.verify_token": "nope"})
    assert r.status_code == 403
    r = await client.get("/webhooks/whatsapp", params={"hub.challenge": "1"})
    assert r.status_code == 403


async def test_bad_signature_is_401(client: httpx.AsyncClient, redis_client: Redis) -> None:
    body, headers = signed(envelope([text_message("hi")]), secret="wrong")
    assert (
        await client.post("/webhooks/whatsapp", content=body, headers=headers)
    ).status_code == 401
    r = await client.post("/webhooks/whatsapp", content=body)
    assert r.status_code == 401
    assert await total_queued(redis_client) == 0


async def test_valid_body_is_queued_once_and_statuses_applied(
    client: httpx.AsyncClient, redis_client: Redis, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await MessageLogger(sessions).log(
        channel_id=CHANNEL_ID,
        phone=PHONE_A,
        direction="outbound",
        type="text",
        body={"text": "hi"},
        wa_message_id="wamid.OUT",
    )
    body, headers = signed(
        envelope([text_message("hi", id="wamid.IN")], [status("wamid.OUT", "delivered")])
    )
    for _ in range(2):
        r = await client.post("/webhooks/whatsapp", content=body, headers=headers)
        assert r.status_code == 200
    assert await total_queued(redis_client) == 1
    async with sessions() as s:
        row = await s.scalar(select(MessageLog).where(MessageLog.wa_message_id == "wamid.OUT"))
    assert row is not None and row.status == "delivered"


async def test_signed_but_malformed_json_is_400(client: httpx.AsyncClient) -> None:
    from app.channel.signature import SIGNATURE_HEADER, sign

    raw = b"{not json"
    r = await client.post(
        "/webhooks/whatsapp", content=raw, headers={SIGNATURE_HEADER: sign(raw, APP_SECRET)}
    )
    assert r.status_code == 400
