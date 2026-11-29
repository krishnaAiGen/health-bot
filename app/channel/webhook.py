"""WhatsApp webhook (PRD 9.1) for the configured provider (WA_PROVIDER):

- twilio (default): form-encoded POST signed with `X-Twilio-Signature` over
  TWILIO_WEBHOOK_URL; bad/missing signature -> 403; answered with an empty TwiML
  `<Response/>` (replies never go in the HTTP response; the worker sends them).
- meta: JSON POST signed with `X-Hub-Signature-256`; bad/missing -> 401; `GET` handshake.

No LLM or agent work happens in the request: verify, dedupe (`wa:seen:{id}`), rate-limit
(`rl:{phone}`), normalize, enqueue to the inbound stream, apply delivery statuses to
`message_log`, answer 200."""

from __future__ import annotations

import hmac
import json
from typing import Annotated, Any
from urllib.parse import parse_qsl

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis

from app.channel.message_log import MessageLogger
from app.channel.normalize import (
    InboundMessage,
    StatusUpdate,
    WebhookBatch,
    parse_twilio_form,
    parse_webhook,
)
from app.channel.queue import InboundQueue, RedisStreamQueue
from app.channel.signature import SIGNATURE_HEADER, verify_signature
from app.channel.twilio_signature import TWILIO_SIGNATURE_HEADER, verify_twilio_signature
from app.config import Settings, get_settings
from app.db import get_session_factory
from app.redis import get_redis

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["whatsapp"])

SEEN_KEY = "wa:seen:{}"
RATE_KEY = "rl:{}"
RATE_WINDOW_S = 60
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'


def seen_key(message_id: str) -> str:
    return SEEN_KEY.format(message_id)


def rate_key(phone: str) -> str:
    return RATE_KEY.format(phone)


def settings_dep() -> Settings:
    return get_settings()


def redis_dep() -> Redis:
    return get_redis()


def queue_dep(
    redis: Annotated[Redis, Depends(redis_dep)],
    settings: Annotated[Settings, Depends(settings_dep)],
) -> InboundQueue:
    return RedisStreamQueue(redis, settings)


def message_log_dep() -> MessageLogger:
    return MessageLogger(get_session_factory())


SettingsDep = Annotated[Settings, Depends(settings_dep)]
RedisDep = Annotated[Redis, Depends(redis_dep)]
QueueDep = Annotated[InboundQueue, Depends(queue_dep)]
LogDep = Annotated[MessageLogger, Depends(message_log_dep)]


@router.get("/whatsapp", response_class=PlainTextResponse)
async def verify(
    settings: SettingsDep,
    mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> Response:
    """Meta's subscription handshake: echo `hub.challenge` if the verify token matches.
    (Twilio has no handshake; with WA_PROVIDER=twilio and no verify token this is a 403.)"""
    expected = settings.wa_verify_token.get_secret_value()
    ok = (
        bool(expected)
        and mode == "subscribe"
        and token is not None
        and hmac.compare_digest(token.encode(), expected.encode())
        and challenge is not None
    )
    if not ok:
        log.warning("wa_verify_rejected")
        return PlainTextResponse("forbidden", status_code=status.HTTP_403_FORBIDDEN)
    return PlainTextResponse(challenge or "")


@router.post("/whatsapp")
async def receive(
    request: Request,
    settings: SettingsDep,
    redis: RedisDep,
    queue: QueueDep,
    message_log: LogDep,
) -> Response:
    raw = await request.body()
    batch: WebhookBatch | None
    if settings.wa_provider == "twilio":
        batch = _twilio_batch(raw, request.headers.get(TWILIO_SIGNATURE_HEADER), settings)
        if batch is None:
            return Response(status_code=status.HTTP_403_FORBIDDEN)
    else:
        secret = settings.wa_app_secret.get_secret_value()
        if not verify_signature(raw, request.headers.get(SIGNATURE_HEADER), secret):
            log.warning("wa_signature_rejected", provider="meta", configured=bool(secret))
            return Response(status_code=status.HTTP_401_UNAUTHORIZED)
        try:
            batch = parse_webhook(json.loads(raw))
        except ValueError:
            log.warning("wa_webhook_bad_json")
            return Response(status_code=status.HTTP_400_BAD_REQUEST)

    for msg in batch.messages:
        await _accept(msg, settings, redis, queue)
    for st in batch.statuses:
        await _apply_status(st, message_log)
    if settings.wa_provider == "twilio":
        return Response(content=EMPTY_TWIML, media_type="text/xml")
    return Response(content='{"status":"ok"}', media_type="application/json")


def _twilio_batch(raw: bytes, signature: str | None, settings: Settings) -> WebhookBatch | None:
    """Verify `X-Twilio-Signature` over the configured public URL, then parse the form.
    Returns None when rejected (fails closed without TWILIO_AUTH_TOKEN/TWILIO_WEBHOOK_URL)."""
    params: list[tuple[str, str]]
    try:
        params = parse_qsl(raw.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        params = []
        signature = None
    token = settings.twilio_auth_token.get_secret_value()
    if not verify_twilio_signature(settings.twilio_webhook_url, params, signature, token):
        log.warning(
            "wa_signature_rejected",
            provider="twilio",
            configured=bool(token and settings.twilio_webhook_url),
        )
        return None
    return parse_twilio_form(dict(params))


async def _accept(
    msg: InboundMessage, settings: Settings, redis: Redis, queue: InboundQueue
) -> int:
    """Dedupe, rate-limit and enqueue one message. Returns 1 if it was queued."""
    key = seen_key(msg.message_id)
    if not await redis.set(key, "1", nx=True, ex=settings.wa_dedupe_ttl_s):
        log.info("wa_duplicate_dropped", message_id=msg.message_id)
        return 0
    if await _over_limit(msg.phone, settings, redis):
        # Dropped on purpose; the dedupe mark stays so a provider retry is dropped as well.
        log.warning("wa_rate_limited", phone=msg.phone, message_id=msg.message_id)
        return 0
    try:
        await queue.publish(msg)
    except Exception:
        # Let the provider redeliver: forget the dedupe mark and fail the request (both
        # Twilio and Meta retry non-2xx responses).
        await redis.delete(key)
        log.exception("wa_enqueue_failed", message_id=msg.message_id)
        raise
    return 1


async def _over_limit(phone: str, settings: Settings, redis: Redis) -> bool:
    """`rl:{phone}`: fixed 60 s window counter (PRD 8.2)."""
    key = rate_key(phone)
    pipe = redis.pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, RATE_WINDOW_S, nx=True)
    count, _ = await pipe.execute()
    return int(count) > settings.wa_rate_limit_per_min


async def _apply_status(st: StatusUpdate, message_log: MessageLogger) -> None:
    try:
        await message_log.update_status(
            wa_message_id=st.wa_message_id,
            status=st.status,
            channel_id=st.channel_id,
            phone=st.phone or None,
            errors=st.errors,
        )
    except Exception:
        # A status is informational; never make the provider redeliver for it.
        log.exception("wa_status_update_failed", status=st.status)
    if st.status == "failed":
        log.warning("wa_delivery_failed", errors=_codes(st.errors))


def _codes(errors: list[dict[str, Any]]) -> list[Any]:
    return [e.get("code") for e in errors]
