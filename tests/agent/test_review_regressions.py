"""Regression tests for phase 3 review findings."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, update

from app.agent.llm import ai_calls, tool_call
from app.agent.nodes.ingest import CONSENT_YES_REPLY
from app.agent.runner import ThreadBusy, thread_lock
from app.appointments.locks import lock_key
from app.appointments.models import Appointment, AppointmentStatus, PendingAction
from app.appointments.service import encode_slot_id
from app.errors import ValidationFailed
from app.patients.models import Patient, PatientRelation
from tests.agent.conftest import Chat, last_tool


def slot(chat: Chat, day: int = 0, hh: int = 17) -> str:
    return encode_slot_id(chat.world.sharma, chat.world.at(day, hh))


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


async def test_turn_that_crashed_mid_confirm_is_repaired_on_next_message(chat: Chat) -> None:
    await consented(chat)
    wa = chat.runtime.deps.wa.inner  # type: ignore[attr-defined]
    real = wa.send_buttons

    async def broken(*a: Any, **k: Any) -> None:
        raise ConnectionError("WhatsApp down")

    wa.send_buttons = broken
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent = await chat.say("book 5pm")
    assert "trouble" in sent[-1].body  # the patient is not left without a reply
    wa.send_buttons = real
    # Next turn: the dangling tool call is answered (FakeChatModel asserts it), the pending
    # action is expired and its hold released.
    chat.llm.push(lambda msgs: "Let's try again: " + last_tool(msgs)["error"])
    sent = await chat.say("hello?")
    assert sent[-1].body.startswith("Let's try again: This step was interrupted")
    async with chat.runtime.deps.sessions() as s:
        action = await s.scalar(select(PendingAction))
    assert action is not None and action.status == "EXPIRED"
    assert (
        await chat.runtime.deps.redis.get(lock_key(chat.world.sharma, chat.world.at(0, 17))) is None
    )


async def test_consent_tap_while_confirmation_open_keeps_waiting(chat: Chat) -> None:
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent = await chat.say("book 5pm")  # new-ish patient: consent buttons + Confirm buttons
    kinds = [m.kind for m in sent]
    assert kinds == ["buttons", "buttons"]
    confirm = sent[1].buttons[0][0]
    sent = await chat.tap("CONSENT:YES")
    assert [m.body for m in sent] == [CONSENT_YES_REPLY]
    assert await chat.paused()
    assert (await chat.runtime.deps.patients.get(chat.world.asha)).memory_consent is True
    chat.llm.push("Booked.")
    await chat.tap(confirm)
    async with chat.runtime.deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.status == AppointmentStatus.CONFIRMED


async def test_confirm_replayed_after_crash_still_books(chat: Chat) -> None:
    """The action was claimed (CONFIRMED) but the process died before the write finished."""
    await consented(chat)
    chat.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot(chat)})))
    sent = await chat.say("book 5pm")
    async with chat.runtime.deps.sessions() as s:
        await s.execute(update(PendingAction).values(status="CONFIRMED"))
        await s.commit()
    chat.llm.push(lambda msgs: "Booked " + last_tool(msgs)["status"])
    sent = await chat.tap(sent[0].buttons[0][0])
    assert sent[-1].body == "Booked booked"


async def test_multi_call_write_executes_after_confirm(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(
            tool_call("list_my_appointments", {}, "r1"),
            tool_call("book_appointment", {"slot_id": slot(chat)}, "w1"),
        )
    )
    sent = await chat.say("show my appointments and book 5pm")
    chat.llm.push(lambda msgs: "Booked at " + last_tool(msgs)["when"])
    sent = await chat.tap(sent[-1].buttons[0][0])
    assert sent[-1].body.startswith("Booked at")


async def test_acting_for_resets_when_guardian_link_removed(chat: Chat) -> None:
    await consented(chat)
    dep = await chat.runtime.deps.patients.add_dependant(
        chat.world.asha, name="Sunita", relation="mother"
    )
    chat.llm.push(ai_calls(tool_call("select_family_member", {"relation_or_name": "mother"})), "ok")
    await chat.say("for my mother")
    assert (await chat.state())["acting_for_id"] == str(dep.patient.id)
    async with chat.runtime.deps.sessions() as s:
        await s.execute(delete(PatientRelation))
        await s.commit()
    chat.llm.push("ok")
    await chat.say("hi")
    assert "Acting for: self" in str(chat.llm.calls[-1][0].content)
    assert (await chat.state())["acting_for_id"] is None


async def test_acting_for_resets_on_a_new_conversation(chat: Chat) -> None:
    await consented(chat)
    await chat.runtime.deps.patients.add_dependant(
        chat.world.asha, name="Sunita", relation="mother"
    )
    chat.llm.push(ai_calls(tool_call("select_family_member", {"relation_or_name": "mother"})), "ok")
    await chat.say("for my mother")
    async with chat.runtime.deps.sessions() as s:  # last message was 2 hours ago
        from datetime import timedelta

        from app.db import utcnow

        await s.execute(
            update(Patient)
            .where(Patient.id == chat.world.asha)
            .values(last_inbound_at=utcnow() - timedelta(hours=2))
        )
        await s.commit()
    chat.llm.push("ok")
    await chat.say("hello again")
    assert (await chat.state())["acting_for_id"] is None


async def test_dependants_are_capped_and_audited(chat: Chat) -> None:
    from app.admin.models import AuditLog
    from app.patients.service import MAX_DEPENDANTS

    patients = chat.runtime.deps.patients
    for i in range(MAX_DEPENDANTS):
        await patients.add_dependant(chat.world.asha, name=f"Kid {i}", relation="child")
    with pytest.raises(ValidationFailed):
        await patients.add_dependant(chat.world.asha, name="One more", relation="child")
    async with chat.runtime.deps.sessions() as s:
        audits = list(
            await s.scalars(select(AuditLog).where(AuditLog.action == "dependant.created"))
        )
    assert len(audits) == MAX_DEPENDANTS


async def test_thread_lock_heartbeat_outlives_ttl(redis_client: Redis) -> None:
    async with thread_lock(redis_client, "t1", ttl_s=1):
        await asyncio.sleep(1.6)  # longer than the TTL; the heartbeat keeps it
        with pytest.raises(ThreadBusy):
            async with thread_lock(redis_client, "t1", ttl_s=1, wait_s=0.2):
                pass
    async with thread_lock(redis_client, "t1", ttl_s=1, wait_s=0.2):
        pass  # released on exit


async def test_dev_chat_refuses_non_loopback_clients(
    world: object, app_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings

    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("10.1.2.3", 5555))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post("/dev/chat", json={"phone": "+919811155555", "text": "hi"})
    assert r.status_code == 403
