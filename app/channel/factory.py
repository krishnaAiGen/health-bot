"""One place that picks the outbound WhatsApp client from settings (inbound worker, scheduler,
dispatcher): Twilio by default, Meta as the alternate provider, the in-memory fake only outside
deployed environments."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import structlog

from app.config import Settings

log = structlog.get_logger(__name__)

LastInbound = Callable[[str], Awaitable[datetime | None]]


def make_whatsapp_client(settings: Settings, *, last_inbound: LastInbound | None = None) -> Any:
    if settings.is_deployed and (problems := settings.channel_config_problems()):
        raise RuntimeError("WhatsApp channel configuration: " + "; ".join(problems))
    if settings.wa_provider == "twilio" and settings.twilio_auth_token.get_secret_value():
        from app.channel.twilio_client import TwilioWhatsAppClient

        return TwilioWhatsAppClient(settings, last_inbound=last_inbound)
    if settings.wa_provider == "meta" and settings.wa_access_token.get_secret_value():
        from app.channel.graph_client import GraphWhatsAppClient

        return GraphWhatsAppClient(settings, last_inbound=last_inbound)
    if settings.is_deployed:
        raise RuntimeError("no WhatsApp provider credentials configured")
    from app.channel.fake_client import FakeWhatsAppClient

    log.warning("using_fake_whatsapp_client", provider=settings.wa_provider)
    return FakeWhatsAppClient()
