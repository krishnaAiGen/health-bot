"""Meta WhatsApp Cloud API client (PRD 9.3), the alternate provider (WA_PROVIDER=meta).

`POST {base}/{version}/{phone_number_id}/messages`.

- The channel id *is* Meta's phone_number_id, so one client serves every hospital number.
- Retries 429, 5xx and connection errors with backoff (`http_retry.send_with_retry`).
- Free-form sends (text, buttons, list) check the 24 h customer-service window when a
  `last_inbound` lookup is given and raise `OutsideSessionWindow`; templates always go.
- The access token is only ever in the Authorization header; it is never logged or put in
  an exception message.
- This client does not write `message_log` itself; wrap it in `LoggingWhatsAppClient`
  (`build_deps` does), which records each send with the wamid returned here."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import structlog

from app.channel.http_retry import Sleep, send_with_retry
from app.channel.whatsapp_client import (
    WA_BUTTON_TITLE_LIMIT,
    WA_INTERACTIVE_BODY_LIMIT,
    WA_LIST_ROW_DESCRIPTION_LIMIT,
    WA_LIST_ROW_TITLE_LIMIT,
    WA_MAX_BUTTONS,
    WA_MAX_LIST_ROWS,
    WA_TEXT_LIMIT,
    LastInbound,
    ListSection,
    OutsideSessionWindow,
    WhatsAppSendError,
    count_rows,
)
from app.config import Settings
from app.db import utcnow

log = structlog.get_logger(__name__)


def wa_recipient(phone: str) -> str:
    """Graph API wants digits only: `+919800000001` -> `919800000001`."""
    return "".join(ch for ch in phone if ch.isdigit())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def text_payload(to: str, text: str) -> dict[str, Any]:
    if not text or len(text) > WA_TEXT_LIMIT:
        raise ValueError("text must be 1-4096 chars; split it first")
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": wa_recipient(to),
        "type": "text",
        "text": {"body": text, "preview_url": False},
    }


def buttons_payload(to: str, body: str, buttons: list[tuple[str, str]]) -> dict[str, Any]:
    if not 1 <= len(buttons) <= WA_MAX_BUTTONS:
        raise ValueError("WhatsApp allows 1-3 reply buttons")
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": wa_recipient(to),
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": _clip(body, WA_INTERACTIVE_BODY_LIMIT)},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": payload, "title": _clip(title, WA_BUTTON_TITLE_LIMIT)},
                    }
                    for payload, title in buttons
                ]
            },
        },
    }


def list_payload(to: str, body: str, button: str, sections: list[ListSection]) -> dict[str, Any]:
    if not 1 <= count_rows(sections) <= WA_MAX_LIST_ROWS:
        raise ValueError("WhatsApp allows 1-10 list rows")
    out_sections = []
    for section in sections:
        rows = []
        for row in section.rows:
            item = {"id": row.id, "title": _clip(row.title, WA_LIST_ROW_TITLE_LIMIT)}
            if row.description:
                item["description"] = _clip(row.description, WA_LIST_ROW_DESCRIPTION_LIMIT)
            rows.append(item)
        out_sections.append({"title": _clip(section.title, WA_LIST_ROW_TITLE_LIMIT), "rows": rows})
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": wa_recipient(to),
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": _clip(body, WA_INTERACTIVE_BODY_LIMIT)},
            "action": {"button": _clip(button, WA_BUTTON_TITLE_LIMIT), "sections": out_sections},
        },
    }


def template_payload(
    to: str, name: str, lang: str, params: list[str], buttons_payloads: list[str] | None
) -> dict[str, Any]:
    components: list[dict[str, Any]] = []
    if params:
        components.append(
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}
        )
    for index, payload in enumerate(buttons_payloads or []):
        components.append(
            {
                "type": "button",
                "sub_type": "quick_reply",
                "index": str(index),
                "parameters": [{"type": "payload", "payload": payload}],
            }
        )
    template: dict[str, Any] = {"name": name, "language": {"code": lang}}
    if components:
        template["components"] = components
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": wa_recipient(to),
        "type": "template",
        "template": template,
    }


def _meta_error(response: httpx.Response) -> tuple[int | None, str | None]:
    try:
        err = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return None, None
    code = err.get("code")
    title = err.get("error_user_title") or err.get("type")
    return (code if isinstance(code, int) else None), (title if isinstance(title, str) else None)


class GraphWhatsAppClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        last_inbound: LastInbound | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._token = settings.wa_access_token
        self._http = http or httpx.AsyncClient(timeout=settings.wa_send_timeout_s)
        self._owns_http = http is None
        self._last_inbound = last_inbound
        self._sleep = sleep
        self._window = timedelta(seconds=settings.wa_session_window_s)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _url(self, channel_id: str) -> str:
        if not channel_id.isdigit():
            raise ValueError("channel id must be a Meta phone_number_id")
        base = self._settings.wa_graph_base_url.rstrip("/")
        return f"{base}/{self._settings.wa_api_version}/{channel_id}/messages"

    async def _check_window(self, to: str) -> None:
        if self._last_inbound is None:
            return
        last = await self._last_inbound(to)
        if last is None or utcnow() - last > self._window:
            raise OutsideSessionWindow("no inbound in the last 24 h; send a template")

    async def _post(self, channel_id: str, body: dict[str, Any], kind: str) -> str:
        url = self._url(channel_id)
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        response = await send_with_retry(
            lambda: self._http.post(url, json=body, headers=headers),
            attempts=self._settings.wa_send_max_attempts,
            backoff_s=self._settings.wa_send_backoff_s,
            sleep=self._sleep,
            error_of=_meta_error,
            kind=kind,
            provider="meta",
        )
        return self._wamid(response)

    @staticmethod
    def _wamid(response: httpx.Response) -> str:
        try:
            messages = response.json().get("messages") or []
            wamid = messages[0].get("id")
        except (ValueError, AttributeError, IndexError):
            wamid = None
        if not isinstance(wamid, str) or not wamid:
            raise WhatsAppSendError(response.status_code, title="response without message id")
        return wamid

    async def send_text(self, channel_id: str, to: str, text: str) -> str:
        await self._check_window(to)
        return await self._post(channel_id, text_payload(to, text), "text")

    async def send_buttons(
        self, channel_id: str, to: str, body: str, buttons: list[tuple[str, str]]
    ) -> str:
        await self._check_window(to)
        return await self._post(channel_id, buttons_payload(to, body, buttons), "buttons")

    async def send_list(
        self, channel_id: str, to: str, body: str, button: str, sections: list[ListSection]
    ) -> str:
        await self._check_window(to)
        return await self._post(channel_id, list_payload(to, body, button, sections), "list")

    async def send_template(
        self,
        channel_id: str,
        to: str,
        name: str,
        lang: str,
        params: list[str],
        buttons_payloads: list[str] | None = None,
    ) -> str:
        body = template_payload(to, name, lang, params, buttons_payloads)
        return await self._post(channel_id, body, "template")
