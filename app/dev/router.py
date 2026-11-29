"""POST /dev/chat (PRD 9.5): run the real graph with the fake WhatsApp client. ENV=dev only."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from app.agent.runner import ThreadBusy, new_message_id
from app.channel.fake_client import FakeWhatsAppClient
from app.channel.normalize import InboundMessage

router = APIRouter(prefix="/dev", tags=["dev"])

DEFAULT_CHANNEL = "100000000000001"  # seed: Lotus Multispeciality Hospital


class DevChatIn(BaseModel):
    phone: str
    text: str | None = Field(None, max_length=4096)
    payload: str | None = Field(None, max_length=200)
    channel_id: str = DEFAULT_CHANNEL

    @model_validator(mode="after")
    def _one_of(self) -> DevChatIn:
        if not (self.text or self.payload):
            raise ValueError("text or payload is required")
        return self


class DevChatOut(BaseModel):
    sent: list[dict[str, Any]]


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@router.post("/chat")
async def dev_chat(body: DevChatIn, request: Request) -> DevChatOut:
    # Defence in depth on top of ENV=dev: no auth here, so only the local machine may call it.
    if request.client is None or request.client.host not in LOOPBACK:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "dev chat is local only")
    runtime = request.app.state.agent
    wa: FakeWhatsAppClient = request.app.state.fake_wa
    start = len(wa.sent)
    try:
        await runtime.runner.handle(
            InboundMessage(
                message_id=new_message_id(),
                channel_id=body.channel_id,
                phone=body.phone,
                type="button" if body.payload else "text",
                text=body.text,
                payload=body.payload,
            )
        )
    except ThreadBusy as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "still answering the previous message"
        ) from exc
    sent = [m for m in wa.sent[start:] if m.to == body.phone]
    return DevChatOut(sent=[{"kind": m.kind, "body": m.body, "buttons": m.buttons} for m in sent])
