"""Twilio WhatsApp client (default provider, PRD 9.3 via Twilio instead of the Graph API).

`POST {api}/2010-04-01/Accounts/{sid}/Messages.json`, form-encoded, HTTP basic auth
(account SID : auth token). Every send returns the Twilio MessageSid, which
`LoggingWhatsAppClient` stores as `message_log.wa_message_id` so status callbacks find it.

- Free text: `Body=...`, only inside the 24 h session window.
- Reply buttons: WhatsApp quick replies need a Twilio Content template (`twilio/quick-reply`).
  `twilio_setup` creates one per button count (1-3) whose body, button ids and titles are
  all variables; we send `ContentSid` + `ContentVariables` (layout in `button_variables`).
  In-session quick replies need no Meta approval.
- Templates (business-initiated, outside the window): the template name from
  app/notifications/templates.py maps to an approved ContentSid via TWILIO_TEMPLATE_SIDS;
  body params are variables 1..n, quick-reply payloads n+1.. .
- Retries 429/5xx/connect errors with backoff (`http_retry`); the auth token is only in the
  basic-auth header and never logged.
- `channel_id` is our sender number (`channels.id`, E.164); TWILIO_WHATSAPP_FROM is the
  fallback for a channel id that is not a number."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.channel.http_retry import Sleep, send_with_retry
from app.channel.whatsapp_client import (
    WA_BUTTON_TITLE_LIMIT,
    WA_MAX_BUTTONS,
    WA_TEXT_LIMIT,
    LastInbound,
    OutsideSessionWindow,
    WhatsAppError,
    WhatsAppSendError,
)
from app.config import Settings
from app.db import utcnow

TWILIO_BUTTON_ID_LIMIT = 128


class TemplateNotConfigured(WhatsAppError):
    """No ContentSid for a template or button count: run twilio_setup / set the mapping."""


def whatsapp_address(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if not digits:
        raise ValueError("not a phone number")
    return f"whatsapp:+{digits}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def button_variables(body: str, buttons: list[tuple[str, str]]) -> dict[str, str]:
    """ContentVariables for the quick-reply templates: "1" = body, then for button i
    (0-based) "2+2i" = its id (comes back as ButtonPayload) and "3+2i" = its title."""
    if not 1 <= len(buttons) <= WA_MAX_BUTTONS:
        raise ValueError("WhatsApp allows 1-3 reply buttons")
    out = {"1": body}
    for i, (payload, title) in enumerate(buttons):
        if len(payload) > TWILIO_BUTTON_ID_LIMIT:
            raise ValueError("button id longer than 128 chars")
        out[str(2 + 2 * i)] = payload
        out[str(3 + 2 * i)] = _clip(title, WA_BUTTON_TITLE_LIMIT)
    return out


def template_variables(params: list[str], buttons_payloads: list[str] | None) -> dict[str, str]:
    values = [*params, *(buttons_payloads or [])]
    return {str(i): v for i, v in enumerate(values, start=1)}


def _twilio_error(response: httpx.Response) -> tuple[int | None, str | None]:
    try:
        data = response.json()
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    code, message = data.get("code"), data.get("message")
    return (code if isinstance(code, int) else None), (
        message[:200] if isinstance(message, str) else None
    )


class TwilioWhatsAppClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        last_inbound: LastInbound | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if not settings.twilio_account_sid or not settings.twilio_auth_token.get_secret_value():
            raise WhatsAppError("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set")
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=settings.wa_send_timeout_s)
        self._owns_http = http is None
        self._last_inbound = last_inbound
        self._sleep = sleep
        self._window = timedelta(seconds=settings.wa_session_window_s)
        self._button_sids = {
            1: settings.twilio_content_sid_buttons1,
            2: settings.twilio_content_sid_buttons2,
            3: settings.twilio_content_sid_buttons3,
        }

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    @property
    def messages_url(self) -> str:
        base = self._settings.twilio_api_base_url.rstrip("/")
        return f"{base}/2010-04-01/Accounts/{self._settings.twilio_account_sid}/Messages.json"

    def _sender(self, channel_id: str) -> str:
        if channel_id.startswith("+") and channel_id[1:].isdigit():
            return whatsapp_address(channel_id)
        if self._settings.twilio_whatsapp_from:
            return whatsapp_address(self._settings.twilio_whatsapp_from)
        raise ValueError("channel id is not a sender number and TWILIO_WHATSAPP_FROM is unset")

    async def _check_window(self, to: str) -> None:
        if self._last_inbound is None:
            return
        last: datetime | None = await self._last_inbound(to)
        if last is None or utcnow() - last > self._window:
            raise OutsideSessionWindow("no inbound in the last 24 h; send a template")

    async def _send(self, channel_id: str, to: str, fields: dict[str, str], kind: str) -> str:
        form = {"From": self._sender(channel_id), "To": whatsapp_address(to), **fields}
        if self._settings.twilio_webhook_url:
            form["StatusCallback"] = self._settings.twilio_webhook_url
        auth = httpx.BasicAuth(
            self._settings.twilio_account_sid, self._settings.twilio_auth_token.get_secret_value()
        )
        response = await send_with_retry(
            lambda: self._http.post(self.messages_url, data=form, auth=auth),
            attempts=self._settings.wa_send_max_attempts,
            backoff_s=self._settings.wa_send_backoff_s,
            sleep=self._sleep,
            error_of=_twilio_error,
            kind=kind,
            provider="twilio",
        )
        try:
            sid = response.json().get("sid")
        except (ValueError, AttributeError):
            sid = None
        if not isinstance(sid, str) or not sid:
            raise WhatsAppSendError(response.status_code, title="response without message sid")
        return sid

    async def send_text(self, channel_id: str, to: str, text: str) -> str:
        if not text or len(text) > WA_TEXT_LIMIT:
            raise ValueError("text must be 1-4096 chars; split it first")
        await self._check_window(to)
        return await self._send(channel_id, to, {"Body": text}, "text")

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> str:
        variables = button_variables(body, buttons)
        content_sid = self._button_sids.get(len(buttons)) or ""
        if not content_sid:
            raise TemplateNotConfigured(
                f"TWILIO_CONTENT_SID_BUTTONS{len(buttons)} is not set; run app.channel.twilio_setup"
            )
        await self._check_window(to)
        fields = {"ContentSid": content_sid, "ContentVariables": json.dumps(variables)}
        return await self._send(channel_id, to, fields, "buttons")

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> str:
        """`lang` is fixed by the approved ContentSid; one SID per template name (and per
        language, if a hospital needs several: map e.g. "appointment_reminder:hi")."""
        sids = self._settings.twilio_template_sids
        content_sid = sids.get(f"{name}:{lang}") or sids.get(name)
        if not content_sid:
            raise TemplateNotConfigured(
                f"no approved ContentSid for template {name!r}; add it to TWILIO_TEMPLATE_SIDS"
            )
        variables = template_variables(params, buttons_payloads)
        fields = {"ContentSid": content_sid}
        if variables:
            fields["ContentVariables"] = json.dumps(variables)
        return await self._send(channel_id, to, fields, "template")


def content_payload(buttons: int, language: str = "en") -> dict[str, Any]:
    """Content API body for the all-variables quick-reply template with `buttons` buttons."""
    if not 1 <= buttons <= WA_MAX_BUTTONS:
        raise ValueError("1-3 buttons")
    variables = {"1": "Please choose"}
    actions = []
    for i in range(buttons):
        variables[str(2 + 2 * i)] = f"OPTION_{i + 1}"
        variables[str(3 + 2 * i)] = f"Option {i + 1}"
        actions.append({"id": f"{{{{{2 + 2 * i}}}}}", "title": f"{{{{{3 + 2 * i}}}}}"})
    return {
        "friendly_name": f"hospital_agent_quick_reply_{buttons}",
        "language": language,
        "variables": variables,
        "types": {
            "twilio/quick-reply": {"body": "{{1}}", "actions": actions},
            "twilio/text": {"body": "{{1}}"},
        },
    }
