"""Shared send-with-retry for the provider REST clients (Twilio, Meta Graph).

Retries 429, 5xx and connection failures with exponential backoff plus jitter, honouring
Retry-After when it is larger. Read timeouts are not retried: the request may already have
been accepted and neither API takes an idempotency key, so a retry could message twice.
Credentials travel only in headers/auth set by the caller and are never logged here."""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable

import httpx
import structlog

from app.channel.whatsapp_client import WhatsAppSendError

log = structlog.get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]
ErrorOf = Callable[[httpx.Response], tuple[int | None, str | None]]
MAX_RETRY_AFTER_S = 30.0
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    try:
        return min(float(raw), MAX_RETRY_AFTER_S) if raw is not None else None
    except ValueError:
        return None


async def send_with_retry(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    attempts: int,
    backoff_s: float,
    sleep: Sleep,
    error_of: ErrorOf,
    kind: str,
    provider: str,
) -> httpx.Response:
    """Run `send` until it returns < 300 or the error is final; raise WhatsAppSendError."""
    for attempt in range(1, attempts + 1):
        delay = backoff_s * 2 ** (attempt - 1)
        try:
            response = await send()
        except _CONNECT_ERRORS as exc:  # never reached the provider: safe to resend
            if attempt == attempts:
                log.warning(
                    "wa_send_failed", provider=provider, kind=kind, error=type(exc).__name__
                )
                raise WhatsAppSendError(0, title=type(exc).__name__) from None
            log.info(
                "wa_send_retry",
                provider=provider,
                kind=kind,
                attempt=attempt,
                error=type(exc).__name__,
            )
            await sleep(delay * (1 + random.random() / 4))  # noqa: S311 jitter, not crypto
            continue
        if response.status_code < 300:
            return response
        code, title = error_of(response)
        retryable = response.status_code == 429 or response.status_code >= 500
        if not retryable or attempt == attempts:
            log.warning(
                "wa_send_failed",
                provider=provider,
                kind=kind,
                status=response.status_code,
                code=code,
                title=title,
            )
            raise WhatsAppSendError(response.status_code, code, title)
        wait = max(delay, retry_after(response) or 0.0)
        log.info(
            "wa_send_retry",
            provider=provider,
            kind=kind,
            attempt=attempt,
            status=response.status_code,
        )
        await sleep(wait * (1 + random.random() / 4))  # noqa: S311 jitter, not crypto
    raise AssertionError("unreachable")  # pragma: no cover
