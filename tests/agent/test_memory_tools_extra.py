"""Memory tools (PRD 6.5, FR-13) and handoff_to_human through the agent, scripted LLM only."""

from __future__ import annotations

from sqlalchemy import select

from app.admin.models import AuditLog, HandoffTicket
from app.agent.llm import ai_calls, tool_call
from app.agent.nodes.ingest import CONSENT_BUTTONS, CONSENT_PROMPT
from app.appointments.models import PendingAction
from app.memory.models import MemoryNote, PatientPreference, PatientPreferenceHistory
from app.memory.service import MemoryService
from tests.agent.conftest import Chat, last_tool


def memory(chat: Chat) -> MemoryService:
    assert chat.runtime.deps.memory is not None
    return chat.runtime.deps.memory


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


async def seed_profile(chat: Chat) -> None:
    """Asha: two preferences and one note."""
    m, w = memory(chat), chat.world
    await m.set_explicit(
        w.asha,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(w.sharma)},
        {"specialty": "cardiology"},
        actor="t",
    )
    await m.set_explicit(w.asha, "timing", "preferred_time_window", "evening", actor="t")
    assert await m.add_note(w.asha, "uses a wheelchair")


async def pending_rows(chat: Chat) -> list[PendingAction]:
    async with chat.runtime.deps.sessions() as s:
        return list(await s.scalars(select(PendingAction)))


# --------------------------------------------------------------------------- update_preference


async def test_update_preference_before_consent_answer_resends_consent_buttons(
    chat: Chat,
) -> None:
    chat.llm.push("Hello!")
    await chat.say("hi")  # first turn: ingest already sent the consent prompt once
    chat.llm.push(
        ai_calls(
            tool_call(
                "update_preference",
                {"category": "timing", "key": "preferred_time_window", "value": "evening"},
            )
        ),
        lambda msgs: last_tool(msgs)["status"] + ": " + last_tool(msgs)["tell_patient"],
    )
    sent = await chat.say("evenings always suit me")
    assert [m.kind for m in sent] == ["buttons", "text"]
    assert sent[0].body == CONSENT_PROMPT and sent[0].buttons == CONSENT_BUTTONS
    assert sent[1].body.startswith("not_saved: Ask them to tap Yes")
    async with chat.runtime.deps.sessions() as s:
        assert await s.scalar(select(PatientPreference)) is None


async def test_update_preference_after_consent_no_does_not_resend_buttons(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, False)
    chat.llm.push(
        ai_calls(
            tool_call(
                "update_preference",
                {"category": "timing", "key": "preferred_time_window", "value": "evening"},
            )
        ),
        lambda msgs: last_tool(msgs)["tell_patient"],
    )
    sent = await chat.say("evenings always suit me")
    assert [m.kind for m in sent] == ["text"]
    assert "chose not to have preferences remembered" in sent[0].body


async def test_update_preference_with_clinical_value_is_refused(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(
            tool_call(
                "update_preference",
                {"category": "practical", "key": "accessibility_needs", "value": "on insulin"},
            )
        ),
        lambda msgs: last_tool(msgs)["error"],
    )
    sent = await chat.say("remember I'm on insulin")
    assert "medical" in sent[-1].body
    async with chat.runtime.deps.sessions() as s:
        assert await s.scalar(select(PatientPreference)) is None


async def test_update_preference_acknowledges_the_preference_it_just_saved(chat: Chat) -> None:
    """With two scoped preferred_doctor rows, `remembered` must name the new one."""
    await consented(chat)
    w = chat.world
    await memory(chat).set_explicit(
        w.asha,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(w.mehta)},
        {"specialty": "orthopedics"},
        actor="t",
    )
    chat.llm.push(
        ai_calls(
            tool_call(
                "update_preference",
                {
                    "category": "doctor",
                    "key": "preferred_doctor",
                    "value": {"doctor_id": str(w.nair)},
                    "scope": {"specialty": "cardiology"},
                },
            )
        ),
        lambda msgs: last_tool(msgs)["remembered"],
    )
    sent = await chat.say("always Dr. Nair for my heart")
    assert sent[-1].body == "preferred doctor for cardiology: Dr. Priya Nair"


# --------------------------------------------------------------------------- get_my_preferences


async def test_get_my_preferences_with_consent_false_returns_nothing_and_is_audited(
    chat: Chat,
) -> None:
    await consented(chat)
    await seed_profile(chat)
    await chat.runtime.deps.patients.set_consent(chat.world.asha, False)
    chat.llm.push(
        ai_calls(tool_call("get_my_preferences")),
        lambda msgs: (
            f"{last_tool(msgs)['preferences']} {last_tool(msgs)['notes']} "
            + last_tool(msgs)["note"]
        ),
    )
    sent = await chat.say("what do you remember about me?")
    assert sent[-1].body.startswith("[] [] Nothing is remembered")
    async with chat.runtime.deps.sessions() as s:
        reads = list(await s.scalars(select(AuditLog).where(AuditLog.action == "memory.read")))
    assert [r.entity_id for r in reads] == [str(chat.world.asha)]


async def test_get_my_preferences_lists_notes_with_preferences(chat: Chat) -> None:
    await consented(chat)
    await seed_profile(chat)
    chat.llm.push(
        ai_calls(tool_call("get_my_preferences")),
        lambda msgs: f"{len(last_tool(msgs)['preferences'])} | {last_tool(msgs)['notes']}",
    )
    sent = await chat.say("what do you remember about me?")
    assert sent[-1].body == "2 | ['uses a wheelchair']"


# --------------------------------------------------------------------------- forget_my_data


async def test_forget_all_preferences_confirms_then_deletes_preferences_but_keeps_notes(
    chat: Chat,
) -> None:
    await consented(chat)
    await seed_profile(chat)
    chat.llm.push(ai_calls(tool_call("forget_my_data", {"scope": "all_preferences"})))
    sent = await chat.say("forget all my preferences")
    assert sent[-1].kind == "buttons"
    assert sent[-1].body == "Please confirm: forget all your saved preferences?"
    assert await memory(chat).list_preferences(chat.world.asha) != []  # nothing before Confirm

    chat.llm.push(lambda msgs: f"{last_tool(msgs)['preferences']}/{last_tool(msgs)['notes']}")
    sent = await chat.tap(sent[-1].buttons[0][0])
    assert sent[-1].body == "2/0"
    assert await memory(chat).list_preferences(chat.world.asha, min_confidence=0) == []
    assert await memory(chat).list_notes(chat.world.asha) == ["uses a wheelchair"]
    async with chat.runtime.deps.sessions() as s:
        reasons = list(await s.scalars(select(PatientPreferenceHistory.reason)))
    assert reasons == ["all preferences forgotten by patient"]


async def test_forget_everything_deletes_preferences_and_notes(chat: Chat) -> None:
    await consented(chat)
    await seed_profile(chat)
    chat.llm.push(ai_calls(tool_call("forget_my_data", {"scope": "everything"})))
    sent = await chat.say("delete everything you know about me")
    assert "delete everything I remember about you" in sent[-1].body
    chat.llm.push(lambda msgs: f"{last_tool(msgs)['preferences']}/{last_tool(msgs)['notes']}")
    sent = await chat.tap(sent[-1].buttons[0][0])
    assert sent[-1].body == "2/1"
    async with chat.runtime.deps.sessions() as s:
        assert await s.scalar(select(PatientPreference)) is None
        assert await s.scalar(select(MemoryNote)) is None
        forget = await s.scalar(select(AuditLog).where(AuditLog.action == "memory.forget"))
    assert forget is not None and forget.payload == {
        "scope": "everything",
        "preferences": 2,
        "notes": 1,
    }


async def test_forget_change_button_deletes_nothing(chat: Chat) -> None:
    await consented(chat)
    await seed_profile(chat)
    chat.llm.push(ai_calls(tool_call("forget_my_data", {"scope": "everything"})))
    sent = await chat.say("delete everything")
    chat.llm.push(lambda msgs: last_tool(msgs)["status"])
    sent = await chat.tap(sent[-1].buttons[1][0])  # Change
    assert sent[-1].body == "not_confirmed"
    assert len(await memory(chat).list_preferences(chat.world.asha)) == 2
    assert await memory(chat).list_notes(chat.world.asha) == ["uses a wheelchair"]


async def test_forget_with_unknown_scope_is_a_tool_error_without_confirmation(
    chat: Chat,
) -> None:
    await consented(chat)
    await seed_profile(chat)
    chat.llm.push(
        ai_calls(tool_call("forget_my_data", {"scope": "my doctor stuff"})),
        lambda msgs: last_tool(msgs)["error"],
    )
    sent = await chat.say("forget my doctor stuff")
    assert [m.kind for m in sent] == ["text"]
    assert sent[0].body.startswith("scope must be preference:<id>")
    assert await pending_rows(chat) == []
    assert not await chat.paused()


async def test_forget_with_malformed_preference_id_is_a_tool_error(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("forget_my_data", {"scope": "preference:not-a-uuid"})),
        lambda msgs: last_tool(msgs)["error"],
    )
    sent = await chat.say("forget that")
    assert sent[-1].body == "Use a preference id from get_my_preferences."
    assert await pending_rows(chat) == []


async def test_forget_another_patients_preference_id_is_not_found(chat: Chat) -> None:
    """Authorization: Asha's LLM passing Rahul's preference id must not touch Rahul's data."""
    await consented(chat)
    w = chat.world
    await chat.runtime.deps.patients.set_consent(w.rahul, True)
    await memory(chat).set_explicit(
        w.rahul, "timing", "preferred_time_window", "morning", actor="t"
    )
    rahul_pref = (await memory(chat).list_preferences(w.rahul))[0]
    chat.llm.push(
        ai_calls(tool_call("forget_my_data", {"scope": f"preference:{rahul_pref.id}"})),
        lambda msgs: last_tool(msgs)["error"],
    )
    sent = await chat.say("forget that preference")
    assert [m.kind for m in sent] == ["text"]
    assert sent[0].body == "I couldn't find that preference."
    assert await pending_rows(chat) == []
    assert [p.id for p in await memory(chat).list_preferences(w.rahul)] == [rahul_pref.id]


# --------------------------------------------------------------------------- handoff_to_human


async def test_handoff_to_human_opens_ticket_and_agent_replies(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("handoff_to_human", {"reason": "patient asked for billing desk"})),
        lambda msgs: last_tool(msgs)["tell_patient"],
    )
    sent = await chat.say("I want to talk to a person about my bill")
    assert [m.body for m in sent] == ["A team member will reply here."]
    state = await chat.state()
    async with chat.runtime.deps.sessions() as s:
        tickets = list(await s.scalars(select(HandoffTicket)))
    assert len(tickets) == 1
    t = tickets[0]
    assert t.reason == "patient asked for billing desk"
    assert t.patient_id == chat.world.asha and t.hospital_id == chat.world.hospital_id
    assert t.thread_id == state["thread_id"] and str(t.status) in ("OPEN", "HandoffStatus.OPEN")
    assert state["handoff"] is True


async def test_handoff_needs_no_confirmation(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(tool_call("handoff_to_human", {"reason": "wants a human"})),
        "Done.",
    )
    await chat.say("human please")
    assert not await chat.paused()
    assert await pending_rows(chat) == []
