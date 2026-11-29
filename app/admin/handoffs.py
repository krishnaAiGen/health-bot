"""GET /admin/handoffs, POST /admin/handoffs/{id}/reply (PRD 9.4).

Also mounts the FAQ document routes (app/admin/documents.py), so phase 8 has one entry in
app/extensions.py ROUTER_MODULES."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.auth import AdminPrincipal, Role, require_role
from app.admin.deps import admin_redis, admin_sessions, admin_whatsapp
from app.admin.documents import router as documents_router
from app.admin.helpdesk import (
    DeliveryFailed,
    Helpdesk,
    NoThread,
    TicketClosed,
    TicketNotFound,
    TicketView,
)
from app.admin.models import HandoffStatus
from app.config import Settings, get_settings

router = APIRouter()
handoffs = APIRouter(prefix="/admin/handoffs", tags=["admin: handoffs"])

HelpdeskStaff = Annotated[AdminPrincipal, Depends(require_role(Role.HELPDESK, Role.HOSPITAL_ADMIN))]


def helpdesk(
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(admin_sessions)],
    redis: Annotated[Redis, Depends(admin_redis)],
) -> Helpdesk:
    return Helpdesk(sessions, redis, wa=None)


def helpdesk_with_wa(
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(admin_sessions)],
    redis: Annotated[Redis, Depends(admin_redis)],
    wa: Annotated[Any, Depends(admin_whatsapp)],
) -> Helpdesk:
    return Helpdesk(sessions, redis, wa)


class TicketOut(BaseModel):
    id: uuid.UUID
    hospital_id: uuid.UUID | None
    patient_id: uuid.UUID | None
    thread_id: str | None
    reason: str | None
    status: HandoffStatus
    created_at: datetime
    bot_paused_for_s: int

    @classmethod
    def of(cls, t: TicketView) -> TicketOut:
        return cls(
            id=t.id,
            hospital_id=t.hospital_id,
            patient_id=t.patient_id,
            thread_id=t.thread_id,
            reason=t.reason,
            status=t.status,
            created_at=t.created_at,
            bot_paused_for_s=t.bot_paused_for_s,
        )


class ReplyIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=4096)
    close: bool = Field(False, description="Close the ticket after sending")


@handoffs.get("")
async def list_handoffs(
    principal: HelpdeskStaff,
    desk: Annotated[Helpdesk, Depends(helpdesk)],
    hospital_id: Annotated[uuid.UUID | None, Query()] = None,
    status_filter: Annotated[HandoffStatus | None, Query(alias="status")] = None,
) -> list[TicketOut]:
    """Open (OPEN + IN_PROGRESS) tickets for the caller's hospitals, oldest first.

    Network-number tickets with no hospital are visible to superadmins only."""
    statuses = [status_filter] if status_filter else [HandoffStatus.OPEN, HandoffStatus.IN_PROGRESS]
    if hospital_id is not None:
        principal.require_hospital(hospital_id)
        scope: list[uuid.UUID] | None = [hospital_id]
        network = False
    else:
        scope = None if principal.is_superadmin else sorted(principal.hospital_ids)
        network = principal.is_superadmin
    tickets = await desk.list_tickets(
        hospital_ids=scope, include_network=network, statuses=statuses
    )
    return [TicketOut.of(t) for t in tickets]


@handoffs.post("/{ticket_id}/reply")
async def reply_to_handoff(
    ticket_id: uuid.UUID,
    body: ReplyIn,
    principal: HelpdeskStaff,
    desk: Annotated[Helpdesk, Depends(helpdesk_with_wa)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> TicketOut:
    """Send the helpdesk agent's text to the patient on WhatsApp and pause the bot on that
    thread for HANDOFF_PAUSE_S (30 min); each reply restarts the pause."""
    try:
        ticket = await desk.get(ticket_id)
    except TicketNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ticket not found") from exc
    principal.require_hospital(ticket.hospital_id)
    try:
        updated = await desk.reply(
            ticket_id,
            body.text,
            actor=principal.actor,
            pause_s=settings.handoff_pause_s,
            close=body.close,
        )
    except TicketClosed as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "ticket is closed") from exc
    except NoThread as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "ticket has no WhatsApp thread") from exc
    except DeliveryFailed as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "message could not be delivered") from exc
    return TicketOut.of(updated)


router.include_router(handoffs)
router.include_router(documents_router)
