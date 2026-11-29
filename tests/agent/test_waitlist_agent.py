"""Waitlist through the agent: join/leave are confirmed writes; OFFER_* taps bypass the LLM."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.agent.llm import ai_calls, tool_call
from app.appointments.models import AppointmentStatus
from app.appointments.service import AppointmentView
from app.db import new_id
from app.extensions import payload_handlers, tool_classes
from app.notifications import templates
from app.tools.waitlist_tools import JoinWaitlist, LeaveWaitlist
from app.waitlist.models import WaitlistEntry, WaitlistEntryStatus
from app.waitlist.service import OFFER_GONE_REPLY, WaitlistService, zset_key
from tests.agent.conftest import Chat, last_tool
from tests.helpers import PHONE_B


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


async def booked(chat: Chat, patient: uuid.UUID, day: int, hh: int) -> AppointmentView:
    deps = chat.runtime.deps
    start = chat.world.at(day, hh)
    hold = await deps.appointments.hold(chat.world.sharma, start, hospital_scope=None)
    return await deps.appointments.book(
        action_id=new_id(),
        patient_id=patient,
        booked_by=patient,
        doctor_id=chat.world.sharma,
        slot_start=start,
        lock_token=hold.token,
        hospital_scope=chat.world.hospital_id,
    )


async def entries(chat: Chat) -> list[WaitlistEntry]:
    async with chat.runtime.deps.sessions() as s:
        return list(await s.scalars(select(WaitlistEntry)))


def test_extension_points_expose_the_waitlist() -> None:
    assert {JoinWaitlist, LeaveWaitlist} <= set(tool_classes())
    handlers = payload_handlers()
    assert {"OFFER_ACCEPT:", "OFFER_DECLINE:"} <= set(handlers)


async def test_join_and_leave_waitlist_need_confirmation(chat: Chat) -> None:
    await consented(chat)
    appt = await booked(chat, chat.world.asha, 3, 17)
    chat.llm.push(
        ai_calls(
            tool_call("join_waitlist", {"appointment_id": str(appt.id), "time_window": "evening"})
        )
    )
    sent = await chat.say("Can I get an earlier slot with Dr Sharma, evenings only?")
    assert sent[-1].kind == "buttons" and "waitlist" in sent[-1].body
    assert "evening" in sent[-1].body
    assert await entries(chat) == []  # nothing written before Confirm

    chat.llm.push("You're on the waitlist. I'll message you if an earlier evening slot opens.")
    sent = await chat.tap(sent[-1].buttons[0][0])
    result = last_tool(chat.llm.calls[-1])
    assert result["status"] == "on_waitlist" and result["time_window"] == "evening"
    [entry] = await entries(chat)
    assert entry.status == WaitlistEntryStatus.ACTIVE and entry.patient_id == chat.world.asha
    assert entry.time_window == {"start": "17:00", "end": "24:00", "label": "evening"}
    redis = chat.runtime.deps.redis
    assert await redis.zscore(zset_key(chat.world.sharma), str(entry.id)) is not None

    # Joining again is refused before any confirmation.
    chat.llm.push(
        ai_calls(tool_call("join_waitlist", {"appointment_id": str(appt.id)})), "Already on it."
    )
    sent = await chat.say("put me on the waitlist again")
    assert [m.kind for m in sent] == ["text"]
    already = {"error": "That appointment is already on the waitlist."}
    assert last_tool(chat.llm.calls[-1]) == already

    chat.llm.push(ai_calls(tool_call("leave_waitlist", {"appointment_id": str(appt.id)})))
    sent = await chat.say("Actually, take me off the waitlist")
    assert sent[-1].kind == "buttons" and "stop looking" in sent[-1].body
    chat.llm.push("Done, you're off the waitlist and keep your appointment.")
    await chat.tap(sent[-1].buttons[0][0])
    assert last_tool(chat.llm.calls[-1])["status"] == "cancelled"
    [entry] = await entries(chat)
    assert entry.status == WaitlistEntryStatus.CANCELLED
    assert (
        await chat.runtime.deps.appointments.get_unscoped(appt.id)
    ).status == AppointmentStatus.CONFIRMED


async def test_cannot_join_with_someone_elses_appointment(chat: Chat) -> None:
    await consented(chat)
    other = await booked(chat, chat.world.rahul, 3, 17)
    chat.llm.push(
        ai_calls(tool_call("join_waitlist", {"appointment_id": str(other.id)})), "Not found."
    )
    sent = await chat.say("waitlist " + str(other.id))
    assert [m.kind for m in sent] == ["text"]
    assert last_tool(chat.llm.calls[-1]) == {"error": "I couldn't find that appointment."}


async def test_offer_buttons_bypass_the_llm(chat: Chat) -> None:
    deps = chat.runtime.deps
    await consented(chat)
    mine = await booked(chat, chat.world.asha, 3, 17)
    freed = await booked(chat, chat.world.rahul, 0, 9)
    wl = WaitlistService.for_agent(deps)
    await wl.join(
        actor_id=chat.world.asha, appointment_id=mine.id, hospital_scope=chat.world.hospital_id
    )
    await deps.appointments.cancel(
        action_id=new_id(),
        appointment_id=freed.id,
        actor_id=chat.world.rahul,
        hospital_scope=chat.world.hospital_id,
    )
    chat.wa.drain()
    offer_id = await wl.on_slot_freed(chat.world.sharma, freed.slot_start)
    [offer] = chat.wa.drain()
    assert offer.kind == "template" and offer.template == templates.WAITLIST_OFFER
    accept_payload = offer.buttons[0][0]
    assert accept_payload == f"OFFER_ACCEPT:{offer_id}"

    calls = len(chat.llm.calls)
    # Someone else tapping the button (forwarded message) changes nothing.
    assert [m.body for m in await chat.tap(accept_payload, phone=PHONE_B)] == [OFFER_GONE_REPLY]
    assert [m.body for m in await chat.tap("OFFER_ACCEPT:not-a-uuid")] == [OFFER_GONE_REPLY]

    sent = await chat.tap(accept_payload)
    assert len(chat.llm.calls) == calls  # no LLM involved
    assert len(sent) == 1 and sent[0].body.startswith("Done! Your appointment with Dr. Anil")
    moved = await deps.appointments.get_unscoped(mine.id)
    assert moved.status == AppointmentStatus.RESCHEDULED
    assert moved.rescheduled_to is not None
    new = await deps.appointments.get_unscoped(moved.rescheduled_to)
    assert new.slot_start == freed.slot_start
    # A second tap repeats the confirmation without booking anything else.
    again = await chat.tap(accept_payload)
    assert again[0].body == sent[0].body
    assert len(await deps.appointments.list_upcoming(chat.world.asha)) == 1


async def test_decline_button(chat: Chat) -> None:
    deps = chat.runtime.deps
    await consented(chat)
    mine = await booked(chat, chat.world.asha, 3, 17)
    freed = await booked(chat, chat.world.rahul, 0, 9)
    wl = WaitlistService.for_agent(deps)
    await wl.join(
        actor_id=chat.world.asha, appointment_id=mine.id, hospital_scope=chat.world.hospital_id
    )
    await deps.appointments.cancel(
        action_id=new_id(),
        appointment_id=freed.id,
        actor_id=chat.world.rahul,
        hospital_scope=chat.world.hospital_id,
    )
    offer_id = await wl.on_slot_freed(chat.world.sharma, freed.slot_start)
    sent = await chat.tap(f"OFFER_DECLINE:{offer_id}")
    assert "stay on the waitlist" in sent[0].body
    assert (await deps.appointments.get_unscoped(mine.id)).slot_start == chat.world.at(3, 17)
    [entry] = await entries(chat)
    assert entry.status == WaitlistEntryStatus.ACTIVE
