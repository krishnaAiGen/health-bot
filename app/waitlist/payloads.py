"""OFFER_ACCEPT:<offer_id> / OFFER_DECLINE:<offer_id> button taps (PRD 7.2, 9.2).

`ingest` calls these with no LLM and sends the returned text as the turn's reply. The tapping
WhatsApp user must be the entry's patient or their live guardian; anything else, a malformed
id, or an unknown offer looks like an offer that is no longer available."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from app.waitlist.service import OFFER_GONE_REPLY, WaitlistService

if TYPE_CHECKING:
    from app.agent.deps import AgentDeps
    from app.channel.normalize import InboundMessage
    from app.extensions import PayloadHandler
    from app.patients.service import PatientView

ACCEPT = "OFFER_ACCEPT:"
DECLINE = "OFFER_DECLINE:"


def _offer_id(payload: str | None, prefix: str) -> uuid.UUID | None:
    try:
        return uuid.UUID((payload or "").strip()[len(prefix) :].strip())
    except ValueError:
        return None


def _handler(
    prefix: str, answer: Callable[[WaitlistService, uuid.UUID, uuid.UUID], Awaitable[str]]
) -> PayloadHandler:
    async def handle(deps: AgentDeps, msg: InboundMessage, patient: PatientView) -> str:
        offer_id = _offer_id(msg.payload, prefix)
        if offer_id is None:
            return OFFER_GONE_REPLY
        return await answer(WaitlistService.for_agent(deps), offer_id, patient.id)

    return handle


PAYLOAD_HANDLERS: dict[str, PayloadHandler] = {
    ACCEPT: _handler(ACCEPT, lambda w, o, p: w.accept(o, p)),
    DECLINE: _handler(DECLINE, lambda w, o, p: w.decline(o, p)),
}
