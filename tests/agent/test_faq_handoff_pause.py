"""Phase 8: a helpdesk reply pauses the bot on that thread (PRD 9.4); emergencies still get
the emergency reply; the pause lapses after its TTL."""

from __future__ import annotations

from sqlalchemy import select

from app.admin.helpdesk import Helpdesk
from app.admin.models import HandoffStatus, HandoffTicket
from app.admin.pause import is_bot_paused, pause_key, resume_bot
from app.agent.llm import ai_calls, tool_call
from app.agent.safety import EMERGENCY_REPLY
from app.channel.models import MessageLog
from tests.agent.conftest import Chat
from tests.helpers import PHONE_B


async def test_handoff_then_helpdesk_reply_pauses_bot_until_ttl(chat: Chat) -> None:
    deps = chat.runtime.deps
    # Patient asks for a person: the agent opens a ticket.
    chat.llm.push(
        ai_calls(tool_call("handoff_to_human", {"reason": "wants to talk to billing"})),
        "A team member will reply here.",
    )
    await chat.say("I want to talk to a person about my bill")
    async with deps.sessions() as s:
        ticket = (await s.scalars(select(HandoffTicket))).one()
    assert ticket.thread_id == f"{chat.channel}:{chat.phone}"

    desk = Helpdesk(deps.sessions, deps.redis, deps.wa)
    chat.wa.drain()
    view = await desk.reply(
        ticket.id, "Hello, billing here. How can I help?", actor="admin:meera", pause_s=1800
    )
    assert view.status == HandoffStatus.IN_PROGRESS
    sent = chat.wa.drain()
    assert [(m.to, m.body) for m in sent] == [(chat.phone, "Hello, billing here. How can I help?")]
    assert await is_bot_paused(deps.redis, ticket.thread_id or "")
    assert 1790 <= await deps.redis.ttl(pause_key(ticket.thread_id or "")) <= 1800

    calls = len(chat.llm.calls)
    assert await chat.say("I was charged twice") == []  # the bot stays quiet
    assert len(chat.llm.calls) == calls
    async with deps.sessions() as s:
        inbound = [
            m.body["text"]
            for m in await s.scalars(
                select(MessageLog)
                .where(MessageLog.direction == "inbound")
                .order_by(MessageLog.created_at)
            )
        ]
    assert inbound[-1] == "I was charged twice"  # logged for the helpdesk

    # Emergencies are never swallowed by the pause.
    sent = await chat.say("my father is unconscious")
    assert [m.body for m in sent if m.kind == "text"] == [EMERGENCY_REPLY.format(number="112")]
    assert len(chat.llm.calls) == calls

    # Other threads are unaffected.
    chat.llm.push("Hello Rahul!")
    assert "Hello Rahul!" in [m.body for m in await chat.say("hi", phone=PHONE_B)]

    # When the pause lapses (TTL), the bot answers again.
    await resume_bot(deps.redis, ticket.thread_id or "")
    chat.llm.push("Back to booking: how can I help?")
    assert "Back to booking: how can I help?" in [m.body for m in await chat.say("thanks")]
