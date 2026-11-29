"""confirm / execute_write failure paths, ingest repair, and concurrent Confirm taps."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from app.agent.llm import ai_calls, tool_call
from app.agent.nodes.ingest import STALE_BUTTON_REPLY
from app.agent.runner import new_message_id
from app.appointments.locks import lock_key
from app.appointments.models import Appointment, AppointmentStatus, PendingAction
from app.appointments.service import encode_slot_id
from app.channel.normalize import InboundMessage
from app.errors import HospitalUnavailable
from tests.agent.conftest import Chat, last_tool
from tests.helpers import PHONE_B

GENERIC = "Something went wrong with that request. Try again or offer a human."


def slot(chat: Chat, day: int = 0, hh: int = 17, mm: int = 0) -> str:
    return encode_slot_id(chat.world.sharma, chat.world.at(day, hh, mm))


async def consented(chat: Chat, *who: Any) -> None:
    for p in who or (chat.world.asha,):
        await chat.runtime.deps.patients.set_consent(p, True)


async def hold_at(chat: Chat, day: int = 0, hh: int = 17, mm: int = 0) -> str | None:
    value = await chat.runtime.deps.redis.get(
        lock_key(chat.world.sharma, chat.world.at(day, hh, mm))
    )
    return None if value is None else str(value)


async def appointments(chat: Chat) -> list[Appointment]:
    async with chat.runtime.deps.sessions() as s:
        return list(await s.scalars(select(Appointment)))


async def actions(chat: Chat) -> dict[str, PendingAction]:
    async with chat.runtime.deps.sessions() as s:
        return {str(a.id): a for a in await s.scalars(select(PendingAction))}


async def ask_to_book(chat: Chat, phone: str | None = None, mm: int = 0) -> str:
    """Script one book_appointment call, return the Confirm payload."""
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat, mm=mm)})))
    sent = await chat.say("book it", **({"phone": phone} if phone else {}))
    assert sent[-1].kind == "buttons"
    return sent[-1].buttons[0][0]


# --------------------------------------------------------------------------- confirm / prepare


async def test_unexpected_error_in_prepare_is_a_generic_tool_error(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await consented(chat)

    async def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("db exploded: password=secret")

    monkeypatch.setattr(chat.runtime.deps.appointments, "hold", boom)
    chat.llm.push(
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
        lambda msgs: last_tool(msgs)["error"],
    )
    sent = await chat.say("book 5pm")
    assert [m.body for m in sent] == [GENERIC]  # internals never reach the LLM or patient
    assert await actions(chat) == {}
    assert not await chat.paused()


# --------------------------------------------------------------------------- execute_write


async def test_hospital_failure_on_confirm_releases_hold_and_tells_the_agent(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await consented(chat)
    confirm = await ask_to_book(chat)
    assert await hold_at(chat) is not None

    async def down(*a: Any, **k: Any) -> None:
        raise HospitalUnavailable()

    monkeypatch.setattr(chat.runtime.deps.appointments, "book", down)
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(confirm)
    assert sent[-1].body == HospitalUnavailable.user_message
    assert await hold_at(chat) is None
    assert await appointments(chat) == []
    assert not await chat.paused()


async def test_unexpected_error_on_confirm_is_generic_and_releases_hold(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await consented(chat)
    confirm = await ask_to_book(chat)

    async def boom(*a: Any, **k: Any) -> None:
        raise KeyError("internal")

    monkeypatch.setattr(chat.runtime.deps.appointments, "book", boom)
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(confirm)
    assert sent[-1].body == GENERIC
    assert await hold_at(chat) is None


async def test_confirm_whose_pending_row_vanished_reports_confirmation_lost(chat: Chat) -> None:
    await consented(chat)
    confirm = await ask_to_book(chat)
    async with chat.runtime.deps.sessions() as s:
        await s.execute(delete(PendingAction))
        await s.commit()
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(confirm)
    assert sent[-1].body == "Confirmation lost; ask again."
    assert await appointments(chat) == []
    assert not await chat.paused()


async def test_pending_action_bound_to_another_thread_is_rejected_and_hold_released(
    chat: Chat,
) -> None:
    """Defence in depth: a pending row whose thread/patient differs from graph state never
    executes, even when the payload matches."""
    await consented(chat)
    confirm = await ask_to_book(chat)
    async with chat.runtime.deps.sessions() as s:
        await s.execute(update(PendingAction).values(thread_id="someone-else"))
        await s.commit()
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(confirm)
    assert sent[-1].body == "Confirmation lost; ask again."
    assert await appointments(chat) == []
    assert await hold_at(chat) is None
    assert [a.status for a in (await actions(chat)).values()] == ["REJECTED"]


async def test_pending_action_of_another_patient_is_rejected(chat: Chat) -> None:
    await consented(chat)
    confirm = await ask_to_book(chat)
    async with chat.runtime.deps.sessions() as s:
        await s.execute(update(PendingAction).values(patient_id=chat.world.rahul))
        await s.commit()
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(confirm)
    assert sent[-1].body == "Confirmation lost; ask again."
    assert await appointments(chat) == []


async def test_tapping_another_patients_confirm_payload_never_executes_their_write(
    chat: Chat,
) -> None:
    """Rahul (own confirmation open) sends Asha's CONFIRM:<id>: his own hold is released as
    'not confirmed'; Asha's action stays pending with its hold, and only she can confirm it."""
    w = chat.world
    await consented(chat, w.asha, w.rahul)
    asha_confirm = await ask_to_book(chat)
    rahul_confirm = await ask_to_book(chat, phone=PHONE_B, mm=30)
    chat.llm.push(lambda msgs: last_tool(msgs)["status"])
    sent = await chat.tap(asha_confirm, phone=PHONE_B)
    assert sent[-1].body == "not_confirmed"
    assert await appointments(chat) == []
    acts = await actions(chat)
    assert acts[asha_confirm.split(":", 1)[1]].status == "PENDING"
    assert acts[rahul_confirm.split(":", 1)[1]].status == "REJECTED"
    assert await hold_at(chat) is not None and await hold_at(chat, mm=30) is None

    chat.llm.push("Booked")
    await chat.tap(asha_confirm)
    booked = await appointments(chat)
    assert [(a.patient_id, a.status) for a in booked] == [(w.asha, AppointmentStatus.CONFIRMED)]


async def test_confirm_tap_from_another_phone_with_nothing_pending_is_stale(chat: Chat) -> None:
    await consented(chat)
    confirm = await ask_to_book(chat)
    sent = await chat.tap(confirm, phone=PHONE_B)
    assert [m.body for m in sent] == [STALE_BUTTON_REPLY]
    assert await chat.paused()  # Asha's confirmation is untouched
    assert await appointments(chat) == []


# --------------------------------------------------------------------------- concurrency


async def test_two_concurrent_confirm_taps_book_exactly_once(chat: Chat) -> None:
    """Duplicate delivery of the Confirm tap arriving concurrently (two webhook workers)."""
    await consented(chat)
    confirm = await ask_to_book(chat)
    chat.llm.push("Booked")  # only one turn may reach the LLM; a second call would assert

    def tap() -> InboundMessage:
        return InboundMessage(
            message_id=new_message_id(),
            channel_id=chat.channel,
            phone=chat.phone,
            type="button",
            payload=confirm,
        )

    runner = chat.runtime.runner
    await asyncio.gather(runner.handle(tap()), runner.handle(tap()))
    sent = chat.wa.drain()
    booked = await appointments(chat)
    assert [a.status for a in booked] == [AppointmentStatus.CONFIRMED]
    assert sorted(m.body for m in sent) == sorted(["Booked", STALE_BUTTON_REPLY])
    assert len(chat.llm.calls) == 2  # the book request + one post-confirm reply


async def test_two_patients_confirming_same_slot_concurrently_one_booked(chat: Chat) -> None:
    """PRD 12 concurrency through the agent: both hold-at-prepare paths race; at most one
    Confirm prompt is shown, and exactly one appointment results."""
    w = chat.world
    await consented(chat, w.asha, w.rahul)
    chat.llm.push(
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
        ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})),
        lambda msgs: "taken",
    )

    def ask(phone: str) -> InboundMessage:
        return InboundMessage(
            message_id=new_message_id(),
            channel_id=chat.channel,
            phone=phone,
            type="text",
            text="book 5pm",
        )

    runner = chat.runtime.runner
    await asyncio.gather(runner.handle(ask(chat.phone)), runner.handle(ask(PHONE_B)))
    sent = chat.wa.drain()
    prompts = [m for m in sent if m.kind == "buttons"]
    assert len(prompts) == 1  # one hold won; the loser was told it was taken
    assert [m.body for m in sent if m.kind == "text"] == ["taken"]
    chat.llm.push("Booked")
    winner = prompts[0]
    await chat.tap(winner.buttons[0][0], phone=winner.to)
    assert len(await appointments(chat)) == 1


# --------------------------------------------------------------------------- ingest


async def test_half_made_confirmation_without_interrupt_is_expired_on_next_message(
    chat: Chat,
) -> None:
    """A run died after `confirm` stored the pending action but before `wait_confirm`
    paused: the next message starts a new turn, ingest expires the action and releases its
    hold."""
    await consented(chat)
    chat.llm.push("Hello!")
    await chat.say("hi")
    deps, w = chat.runtime.deps, chat.world
    state = await chat.state()
    hold = await deps.appointments.hold(w.sharma, w.at(0, 17), hospital_scope=w.hospital_id)
    action = await deps.pending.create(
        thread_id=state["thread_id"],
        patient_id=w.asha,
        tool_name="book_appointment",
        args={
            "doctor_id": str(w.sharma),
            "start": w.at(0, 17).isoformat(),
            "patient_id": str(w.asha),
            "reason": None,
        },
        lock_token=hold.token,
        ttl_s=300,
    )
    config = chat.runtime.runner.config(state["thread_id"])
    await chat.runtime.graph.aupdate_state(
        config,
        {"pending_action_id": str(action.id), "pending_tool_call_id": "gone"},
        as_node="confirm",
    )
    assert not await chat.paused()

    chat.llm.push("How can I help?")
    sent = await chat.say("hello again")
    assert sent[-1].body == "How can I help?"
    assert (await actions(chat))[str(action.id)].status == "EXPIRED"
    assert await hold_at(chat) is None
    after = await chat.state()
    assert after.get("pending_action_id") is None and after.get("pending_tool_call_id") is None


async def test_blank_text_message_ends_turn_without_llm_or_reply(chat: Chat) -> None:
    await consented(chat)
    sent = await chat.say("   ")
    assert sent == []
    assert chat.llm.calls == []
