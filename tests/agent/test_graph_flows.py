"""Deterministic agent tests (PRD 12 'Agent (deterministic)' + phase 3 exit criteria)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from app.admin.models import HandoffTicket
from app.agent.llm import ai_calls, tool_call
from app.agent.nodes.ingest import CONSENT_PROMPT, CONSENT_YES_REPLY, STALE_BUTTON_REPLY
from app.appointments.locks import lock_key
from app.appointments.models import Appointment, AppointmentStatus, PendingAction
from app.appointments.service import encode_slot_id
from app.events.models import OutboxEvent
from app.patients.models import Patient
from tests.agent.conftest import Chat, last_tool, tool_results
from tests.helpers import PHONE_B


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


def slot(chat: Chat, day: int = 0, hh: int = 17, mm: int = 0) -> str:
    return encode_slot_id(chat.world.sharma, chat.world.at(day, hh, mm))


async def tickets(chat: Chat) -> list[HandoffTicket]:
    async with chat.runtime.deps.sessions() as s:
        return list(await s.scalars(select(HandoffTicket)))


# --------------------------------------------------------------------------- consent (FR-1)


async def test_new_patient_gets_consent_prompt_and_yes_sets_consent(chat: Chat) -> None:
    chat.llm.push("Hello! How can I help you today?")
    sent = await chat.say("hi", phone="+919811100000")
    assert [m.kind for m in sent] == ["buttons", "text"]
    assert sent[0].body == CONSENT_PROMPT
    assert [p for p, _ in sent[0].buttons] == ["CONSENT:YES", "CONSENT:NO"]
    calls_before = len(chat.llm.calls)
    sent = await chat.tap("CONSENT:YES", phone="+919811100000")
    assert [m.body for m in sent] == [CONSENT_YES_REPLY]
    assert len(chat.llm.calls) == calls_before  # no LLM call for the button
    p = await chat.runtime.deps.patients.get_by_phone("+919811100000")
    assert p is not None and p.memory_consent is True
    # Asked once per thread only.
    chat.llm.push("Sure.")
    assert [m.kind for m in await chat.say("thanks", phone="+919811100000")] == ["text"]


async def test_typed_yes_is_not_taken_as_consent(chat: Chat) -> None:
    """Code review: 'yes' may answer the agent's question, so only the button records consent."""
    chat.llm.push("Shall I check Dr Sharma's slots?", "Checking now.")
    await chat.say("book a cardiologist")
    await chat.say("yes")
    assert (await chat.runtime.deps.patients.get(chat.world.asha)).memory_consent is None
    assert len(chat.llm.calls) == 2  # the reply reached the agent


# --------------------------------------------------------------------------- read loop


async def test_read_tool_loop_then_reply(chat: Chat) -> None:
    await consented(chat)
    day = chat.world.day1.isoformat()

    def pick_slots(msgs: list[BaseMessage]) -> AIMessage:
        doctors = last_tool(msgs)["doctors"]
        assert doctors[0]["name"] in {"Dr. Anil Sharma", "Dr. Priya Nair"}
        assert all(d["hospital"] == "Lotus Hospital" for d in doctors)  # channel scope
        return ai_calls(
            tool_call(
                "get_available_slots",
                {"doctor_id": doctors[0]["doctor_id"], "date_from": day, "time_of_day": "evening"},
            )
        )

    def answer(msgs: list[BaseMessage]) -> str:
        slots = last_tool(msgs)["slots"]
        assert len(slots) == 3 and all("PM" in s["when"] for s in slots)
        return "1. " + slots[0]["when"]

    chat.llm.push(ai_calls(tool_call("search_doctors", {"specialty": "heart"})), pick_slots, answer)
    sent = await chat.say("Book a cardiologist tomorrow evening")
    assert [m.kind for m in sent] == ["text"] and sent[0].body.startswith("1. ")
    assert len(chat.llm.calls) == 3
    system = chat.llm.calls[0][0].content
    assert "Lotus Hospital" in str(system) and "Asha" in str(system)


# --------------------------------------------------------------------------- confirm flow


async def test_write_confirm_interrupt_resume_executes(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent = await chat.say("book the 5pm slot")
    assert [m.kind for m in sent] == ["buttons"]
    assert "Dr. Anil Sharma" in sent[0].body and "for you" in sent[0].body
    confirm_payload = sent[0].buttons[0][0]
    assert confirm_payload.startswith("CONFIRM:")
    assert await chat.paused()
    assert await chat.runtime.deps.redis.get(lock_key(chat.world.sharma, chat.world.at(0, 17)))

    chat.llm.push(lambda msgs: f"Booked: {last_tool(msgs)['when']}")
    sent = await chat.tap(confirm_payload)
    assert not await chat.paused()
    assert sent[-1].body.startswith("Booked: ")
    async with chat.runtime.deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
        action = await s.scalar(select(PendingAction))
    assert appt is not None and appt.status == AppointmentStatus.CONFIRMED
    assert appt.patient_id == chat.world.asha and appt.booked_by == chat.world.asha
    assert action is not None and action.status == "CONFIRMED" and appt.action_id == action.id

    # A replayed Confirm tap (duplicate delivery) books nothing new.
    sent = await chat.tap(confirm_payload)
    assert sent[0].body == STALE_BUTTON_REPLY
    async with chat.runtime.deps.sessions() as s:
        assert len(list(await s.scalars(select(Appointment)))) == 1


async def test_other_text_instead_of_confirm_releases_hold_and_replans(chat: Chat) -> None:
    """PRD 12: 'actually make it Friday' instead of Confirm -> hold released, agent re-plans."""
    await consented(chat)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    await chat.say("book 5pm")

    def replan(msgs: list[BaseMessage]) -> str:
        assert last_tool(msgs) == {
            "status": "not_confirmed",
            "patient_said": "actually make it Friday",
        }
        assert isinstance(msgs[-1], HumanMessage) and msgs[-1].content == "actually make it Friday"
        return "Sure, here are Friday slots…"

    chat.llm.push(replan)
    sent = await chat.say("actually make it Friday")
    assert sent[-1].body.startswith("Sure")
    assert (
        await chat.runtime.deps.redis.get(lock_key(chat.world.sharma, chat.world.at(0, 17))) is None
    )
    async with chat.runtime.deps.sessions() as s:
        action = await s.scalar(select(PendingAction))
        assert action is not None and action.status == "REJECTED"
        assert await s.scalar(select(Appointment)) is None


async def test_change_button_rejects(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent = await chat.say("book 5pm")
    change = sent[0].buttons[1][0]
    chat.llm.push(lambda msgs: "No problem, what would you prefer?")
    await chat.tap(change)
    assert tool_results(chat.llm.calls[-1])[-1]["status"] == "not_confirmed"


async def test_emergency_while_confirmation_pending_still_short_circuits(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    await chat.say("book 5pm")
    calls = len(chat.llm.calls)
    sent = await chat.say("my father is unconscious")
    assert "112" in sent[-1].body
    assert len(chat.llm.calls) == calls
    assert len(await tickets(chat)) == 1


async def test_taken_slot_at_prepare_returns_alternatives(chat: Chat) -> None:
    await consented(chat)
    await chat.runtime.deps.appointments.hold(
        chat.world.sharma, chat.world.at(0, 17), hospital_scope=None
    )
    chat.llm.push(
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
        lambda msgs: "That one just went. " + str(len(last_tool(msgs)["alternatives"])),
    )
    sent = await chat.say("book 5pm")
    result = last_tool(chat.llm.calls[-1])
    assert result["error"] == "That slot was just taken." and len(result["alternatives"]) == 3
    assert sent[-1].body == "That one just went. 3"
    assert not await chat.paused()


# --------------------------------------------------------------------------- guards


async def test_step_cap_hands_off(chat: Chat) -> None:
    await consented(chat)
    chat.llm.script = [ai_calls(tool_call("list_my_appointments"))]
    chat.llm.repeat_last = True
    sent = await chat.say("what's going on")
    assert len(chat.llm.calls) == chat.runtime.deps.settings.max_agent_steps
    assert "colleague" in sent[-1].body
    assert [t.reason for t in await tickets(chat)] == ["agent step cap (6) reached"]


async def test_emergency_short_circuits_without_llm(chat: Chat) -> None:
    sent = await chat.say("I have severe chest pain")
    assert chat.llm.calls == []
    assert any("112" in m.body for m in sent)
    t = await tickets(chat)
    assert len(t) == 1 and t[0].reason == "emergency keywords detected"


async def test_medical_advice_request_adds_refusal_guidance(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push("I can't give medical advice, but I can book a doctor.")
    await chat.say("what medicine should I take for fever")
    assert "can't give medical advice" in str(chat.llm.calls[0][0].content)


async def test_reads_run_first_and_only_one_write_is_confirmed(chat: Chat) -> None:
    await consented(chat)
    appt = await chat.runtime.deps.appointments.hold(
        chat.world.nair, chat.world.at(1, 9), hospital_scope=None
    )
    del appt
    multi = ai_calls(
        tool_call("book_appointment", {"slot_id": slot(chat)}, "c1"),
        tool_call(
            "cancel_appointment", {"appointment_id": "00000000-0000-0000-0000-000000000000"}, "c2"
        ),
        tool_call("list_my_appointments", {}, "c3"),
    )
    chat.llm.push(multi)
    sent = await chat.say("book 5pm and cancel the other one")
    assert [m.kind for m in sent] == ["buttons"]
    state = await chat.state()
    tool_msgs = {
        m.tool_call_id: json.loads(str(m.content))
        for m in state["messages"]
        if isinstance(m, ToolMessage)
    }
    assert set(tool_msgs) == {"c2", "c3"}  # c1 waits for the patient's Confirm
    assert "one change" in tool_msgs["c2"]["error"]
    assert tool_msgs["c3"] == {"appointments": []}


async def test_stale_confirm_button_without_pending_does_not_call_llm(chat: Chat) -> None:
    sent = await chat.tap("CONFIRM:0196f2c0-0000-7000-8000-000000000000")
    assert [m.body for m in sent] == [STALE_BUTTON_REPLY]
    assert chat.llm.calls == []


# --------------------------------------------------------------------------- identity / scope


async def test_identity_args_from_llm_are_ignored(chat: Chat) -> None:
    """PRD 10: the LLM can never set patient_id. Extra args are dropped by the schema."""
    await consented(chat)
    chat.llm.push(
        ai_calls(
            tool_call(
                "book_appointment", {"slot_id": slot(chat), "patient_id": str(chat.world.rahul)}
            )
        )
    )
    sent = await chat.say("book it")
    chat.llm.push("Done")
    await chat.tap(sent[0].buttons[0][0])
    async with chat.runtime.deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.patient_id == chat.world.asha


async def test_cannot_cancel_someone_elses_appointment(chat: Chat) -> None:
    deps = chat.runtime.deps
    hold = await deps.appointments.hold(chat.world.sharma, chat.world.at(0, 9), hospital_scope=None)
    from app.db import new_id

    other = await deps.appointments.book(
        action_id=new_id(),
        patient_id=chat.world.rahul,
        booked_by=chat.world.rahul,
        doctor_id=chat.world.sharma,
        slot_start=chat.world.at(0, 9),
        lock_token=hold.token,
        hospital_scope=None,
    )
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("cancel_appointment", {"appointment_id": str(other.id)})),
        "I couldn't find that one.",
    )
    sent = await chat.say("cancel appointment " + str(other.id))
    assert [m.kind for m in sent] == ["text"]  # no confirmation offered
    assert last_tool(chat.llm.calls[-1]) == {"error": "I couldn't find that appointment."}


async def test_doctor_from_another_hospital_is_not_found(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("get_available_slots", {"doctor_id": str(chat.world.iyer)})),
        "Not available.",
    )
    await chat.say("slots for dr iyer")
    assert last_tool(chat.llm.calls[-1]) == {"error": "I couldn't find that doctor."}


async def test_bad_tool_args_and_unknown_tool_become_tool_errors(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("get_available_slots", {}), tool_call("drop_tables", {}, "x")), "Sorry."
    )
    await chat.say("slots")
    results = tool_results(chat.llm.calls[-1])
    assert "Invalid arguments (doctor_id)" in results[0]["error"]
    assert results[1] == {"error": "Unknown tool drop_tables."}


# --------------------------------------------------------------------------- family (FR-8)


async def test_book_for_mother_creates_dependant_and_books_for_her(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("select_family_member", {"relation_or_name": "my mother"})),
        lambda msgs: "What is your mother's full name?",
    )
    await chat.say("book for my mother")
    assert last_tool(chat.llm.calls[-1])["status"] == "not_found"

    chat.llm.push(
        ai_calls(
            tool_call(
                "select_family_member", {"relation_or_name": "mother", "name": "Sunita Verma"}
            )
        ),
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
    )
    sent = await chat.say("Sunita Verma")
    assert "for Sunita Verma" in sent[-1].body
    assert (await chat.state())["acting_for_name"] == "Sunita Verma"
    chat.llm.push("Booked for your mother.")
    await chat.tap(sent[-1].buttons[0][0])
    async with chat.runtime.deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
        mom = await s.scalar(select(Patient).where(Patient.name == "Sunita Verma"))
    assert appt is not None and mom is not None
    assert appt.patient_id == mom.id and appt.booked_by == chat.world.asha
    assert "Acting for: Sunita Verma" in str(chat.llm.calls[-1][0].content)


# --------------------------------------------------------------------------- cancel / reschedule


async def _booked(chat: Chat, day: int, hh: int) -> Any:
    from app.db import new_id

    deps = chat.runtime.deps
    hold = await deps.appointments.hold(
        chat.world.sharma, chat.world.at(day, hh), hospital_scope=None
    )
    return await deps.appointments.book(
        action_id=new_id(),
        patient_id=chat.world.asha,
        booked_by=chat.world.asha,
        doctor_id=chat.world.sharma,
        slot_start=chat.world.at(day, hh),
        lock_token=hold.token,
        hospital_scope=None,
    )


async def test_cancel_with_two_upcoming_asks_then_cancels(chat: Chat) -> None:
    await consented(chat)
    a1, a2 = await _booked(chat, 1, 9), await _booked(chat, 2, 9)

    def which(msgs: list[BaseMessage]) -> str:
        assert len(last_tool(msgs)["appointments"]) == 2
        return "Which one: 1) tomorrow 9 AM or 2) day after 9 AM?"

    chat.llm.push(ai_calls(tool_call("list_my_appointments")), which)
    sent = await chat.say("Cancel my appointment")
    assert sent[-1].body.startswith("Which one")
    chat.llm.push(ai_calls(tool_call("cancel_appointment", {"appointment_id": str(a2.id)})))
    sent = await chat.say("the second one")
    assert sent[-1].kind == "buttons" and "cancel your appointment" in sent[-1].body
    chat.llm.push("Cancelled.")
    await chat.tap(sent[-1].buttons[0][0])
    assert (
        await chat.runtime.deps.appointments.get_unscoped(a2.id)
    ).status == AppointmentStatus.CANCELLED
    assert (
        await chat.runtime.deps.appointments.get_unscoped(a1.id)
    ).status == AppointmentStatus.CONFIRMED
    async with chat.runtime.deps.sessions() as s:
        types = [str((r.payload or {})["type"]) for r in await s.scalars(select(OutboxEvent))]
    assert "slot.freed" in types


async def test_reschedule_through_the_agent(chat: Chat) -> None:
    await consented(chat)
    old = await _booked(chat, 2, 9)
    chat.llm.push(
        ai_calls(
            tool_call(
                "reschedule_appointment",
                {"appointment_id": str(old.id), "new_slot_id": slot(chat, 0, 17)},
            )
        )
    )
    sent = await chat.say("move it to tomorrow 5pm")
    assert "move the appointment" in sent[-1].body
    chat.llm.push(lambda msgs: "Moved to " + last_tool(msgs)["when"])
    sent = await chat.tap(sent[-1].buttons[0][0])
    assert sent[-1].body.startswith("Moved to")
    assert (
        await chat.runtime.deps.appointments.get_unscoped(old.id)
    ).status == AppointmentStatus.RESCHEDULED


async def test_two_patients_confirming_same_slot_one_gets_alternatives(chat: Chat) -> None:
    """PRD 12: exactly one booked; the other gets 'just taken' + alternatives."""
    await consented(chat)
    await chat.runtime.deps.patients.set_consent(chat.world.rahul, True)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent_a = await chat.say("book 5pm")
    assert sent_a[0].kind == "buttons"
    chat.llm.push(
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
        lambda msgs: "Taken; try " + last_tool(msgs)["alternatives"][0]["when"],
    )
    sent_b = await chat.say("book 5pm", phone=PHONE_B)
    assert sent_b[-1].kind == "text" and sent_b[-1].body.startswith("Taken; try")
    chat.llm.push("Booked")
    await chat.tap(sent_a[0].buttons[0][0])
    async with chat.runtime.deps.sessions() as s:
        assert len(list(await s.scalars(select(Appointment)))) == 1
