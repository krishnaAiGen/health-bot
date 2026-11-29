"""PRD 12 memory acceptance scenarios, through the agent and the event pipeline."""

from __future__ import annotations

import json
from datetime import timedelta

from langchain_core.messages import BaseMessage
from sqlalchemy import select

from app.admin.models import AuditLog
from app.agent.llm import FakeChatModel, ai_calls, tool_call
from app.db import new_id, utcnow
from app.events.bus import InProcessEventBus
from app.events.relay import OutboxDispatcher
from app.memory.consumers import register
from app.memory.jobs import emit_conversation_ended
from app.memory.models import MemoryNote, PatientPreference, PatientPreferenceHistory
from app.scheduler.models import ScheduledJob
from tests.agent.conftest import Chat, last_tool


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


def doctors_in(msgs: list[BaseMessage]) -> list[str]:
    return [d["name"] for d in last_tool(msgs)["doctors"]]


async def dispatch(chat: Chat, small: FakeChatModel | None = None) -> None:
    deps = chat.runtime.deps
    assert deps.memory is not None
    bus = InProcessEventBus(deps.sessions)
    register(bus, deps.memory, small or chat.small, deps.message_log, deps.appointments)
    await OutboxDispatcher(deps.sessions, bus).run_once()


async def test_explicit_preference_puts_that_doctor_first_next_time(chat: Chat) -> None:
    """'I always want Dr. Nair for heart checkups' -> saved scoped cardiology -> next 'book a
    heart checkup' lists Dr. Nair first (alphabetically Dr. Anil Sharma would come first)."""
    await consented(chat)
    w = chat.world
    chat.llm.push(
        ai_calls(tool_call("search_doctors", {"name": "Nair"})),
        lambda msgs: ai_calls(
            tool_call(
                "update_preference",
                {
                    "category": "doctor",
                    "key": "preferred_doctor",
                    "value": {"doctor_id": last_tool(msgs)["doctors"][0]["doctor_id"]},
                    "scope": {"specialty": "heart"},
                },
            )
        ),
        lambda msgs: "Noted: " + last_tool(msgs)["remembered"],
    )
    sent = await chat.say("I always want Dr. Nair for heart checkups")
    assert sent[-1].body == "Noted: preferred doctor for cardiology: Dr. Priya Nair"
    async with chat.runtime.deps.sessions() as s:
        pref = await s.scalar(select(PatientPreference))
    assert pref is not None and pref.source == "EXPLICIT" and pref.confidence == 1.0
    assert pref.scope == {"specialty": "cardiology"} and pref.value["doctor_id"] == str(w.nair)

    chat.llm.push(
        ai_calls(tool_call("search_doctors", {"specialty": "heart"})),
        lambda msgs: "First: " + doctors_in(msgs)[0],
    )
    sent = await chat.say("book a heart checkup")
    assert sent[-1].body == "First: Dr. Priya Nair"
    assert "preferred doctor for cardiology: Dr. Priya Nair" in str(chat.llm.calls[-2][0].content)


async def test_explicit_sharma_preference_is_in_prompt_and_ranking(chat: Chat) -> None:
    """The literal PRD scenario with Dr. Sharma; ranking also beats Nair's evening slots."""
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    await deps.memory.set_explicit(
        chat.world.asha,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(chat.world.sharma)},
        {"specialty": "cardiology"},
        actor="t",
    )
    await deps.memory.set_explicit(
        chat.world.asha, "timing", "preferred_time_window", "evening", actor="t"
    )
    chat.llm.push(
        ai_calls(tool_call("search_doctors", {"specialty": "cardiology"})),
        lambda msgs: ai_calls(
            tool_call(
                "get_available_slots",
                {
                    "doctor_id": last_tool(msgs)["doctors"][0]["doctor_id"],
                    "date_from": chat.world.day1.isoformat(),
                },
            )
        ),
        lambda msgs: last_tool(msgs)["slots"][0]["when"],
    )
    sent = await chat.say("book a heart checkup")
    assert sent[-1].body.endswith("5:00 PM")  # evening preference ranks first
    prompt = str(chat.llm.calls[0][0].content)
    assert "Dr. Anil Sharma" in prompt and "preferred time window: evening" in prompt


async def test_inference_after_three_evening_bookings(chat: Chat) -> None:
    await consented(chat)
    deps, w = chat.runtime.deps, chat.world
    for day in range(3):
        hold = await deps.appointments.hold(w.sharma, w.at(day, 18), hospital_scope=None)
        await deps.appointments.book(
            action_id=new_id(),
            patient_id=w.asha,
            booked_by=w.asha,
            doctor_id=w.sharma,
            slot_start=w.at(day, 18),
            lock_token=hold.token,
            hospital_scope=None,
        )
    await dispatch(chat)
    assert deps.memory is not None
    prefs = {p.key: p for p in await deps.memory.list_preferences(w.asha)}
    assert prefs["preferred_doctor"].value["doctor_id"] == str(w.sharma)
    # exactly the PRD confidences: each booking counts once (code review: no inflation)
    assert prefs["preferred_doctor"].confidence == 0.8
    assert prefs["preferred_time_window"].value["label"] == "evening"
    assert prefs["preferred_time_window"].confidence == 0.7
    assert all(p.source == "INFERRED" for p in prefs.values())
    await dispatch(chat)  # replay delivers nothing new; nothing is double-counted
    again = {p.key: p for p in await deps.memory.list_preferences(w.asha)}
    assert again["preferred_doctor"].evidence_count == prefs["preferred_doctor"].evidence_count


async def test_what_do_you_remember_and_forget_my_doctor_preference(chat: Chat) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    await deps.memory.set_explicit(
        chat.world.asha,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(chat.world.sharma)},
        {"specialty": "cardiology"},
        actor="t",
    )
    await deps.memory.set_explicit(
        chat.world.asha, "timing", "preferred_time_window", "evening", actor="t"
    )
    chat.llm.push(
        ai_calls(tool_call("get_my_preferences")),
        lambda msgs: "\n".join(p["label"] for p in last_tool(msgs)["preferences"]),
    )
    sent = await chat.say("What do you remember about me?")
    assert "preferred doctor for cardiology: Dr. Anil Sharma" in sent[-1].body
    assert "preferred time window: evening" in sent[-1].body

    def forget(msgs: list[BaseMessage]) -> object:
        pref = next(p for p in last_tool(msgs)["preferences"] if "doctor" in p["label"])
        return ai_calls(
            tool_call("forget_my_data", {"scope": f"preference:{pref['preference_id']}"})
        )

    chat.llm.push(ai_calls(tool_call("get_my_preferences")), forget)
    sent = await chat.say("forget my doctor preference")
    assert sent[-1].kind == "buttons" and "forget preferred doctor for cardiology" in sent[-1].body
    chat.llm.push(lambda msgs: "Forgotten " + str(last_tool(msgs)["preferences"]))
    sent = await chat.tap(sent[-1].buttons[0][0])
    assert sent[-1].body == "Forgotten 1"
    assert [p.key for p in await deps.memory.list_preferences(chat.world.asha)] == [
        "preferred_time_window"
    ]
    async with deps.sessions() as s:
        actions = list(await s.scalars(select(AuditLog.action)))
        hist = list(await s.scalars(select(PatientPreferenceHistory.reason)))
    assert "memory.forget" in actions and "memory.read" in actions
    assert "forgotten by patient" in hist


async def test_consent_false_writes_nothing_on_any_path(chat: Chat) -> None:
    deps, w = chat.runtime.deps, chat.world
    await deps.patients.set_consent(w.asha, False)
    # 1. explicit, in-turn
    chat.llm.push(
        ai_calls(
            tool_call(
                "update_preference",
                {"category": "timing", "key": "preferred_time_window", "value": "evening"},
            )
        ),
        lambda msgs: last_tool(msgs)["status"],
    )
    sent = await chat.say("evenings always suit me")
    assert sent[-1].body == "not_saved"
    # 2. inference
    for day in range(3):
        hold = await deps.appointments.hold(w.sharma, w.at(day, 18), hospital_scope=None)
        await deps.appointments.book(
            action_id=new_id(),
            patient_id=w.asha,
            booked_by=w.asha,
            doctor_id=w.sharma,
            slot_start=w.at(day, 18),
            lock_token=hold.token,
            hospital_scope=None,
        )
    # 3. extraction on conversation.ended
    async with deps.sessions() as s:
        emit_conversation_ended(
            s,
            {
                "patient_id": str(w.asha),
                "channel_id": chat.channel,
                "phone": chat.phone,
                "thread_id": "x",
                "started_at": None,
            },
        )
        await s.commit()
    small = FakeChatModel(script=['{"preferences": [], "notes": ["uses a wheelchair"]}'])
    await dispatch(chat, small)
    assert small.calls == []  # the extractor never even called the model
    async with deps.sessions() as s:
        assert await s.scalar(select(PatientPreference)) is None
        assert await s.scalar(select(MemoryNote)) is None
    # no conversation.ended job is scheduled either
    async with deps.sessions() as s:
        types = list(await s.scalars(select(ScheduledJob.type)))
    assert "conversation.ended" not in types


async def test_extractor_saves_lasting_preferences_and_notes(chat: Chat) -> None:
    await consented(chat)
    chat.llm.script = ["Sure."]
    chat.llm.repeat_last = True
    await chat.say("Evenings always suit me better, I work days.")
    await chat.say("Also I use a wheelchair.")
    state = await chat.state()
    async with chat.runtime.deps.sessions() as s:
        types = list(await s.scalars(select(ScheduledJob.type)))
    assert "conversation.ended" in types  # debounced by the runner
    reply = json.dumps(
        {
            "preferences": [
                {
                    "category": "timing",
                    "key": "preferred_time_window",
                    "value": "evening",
                    "explicit": True,
                    "quote": "Evenings always suit me better",
                },
                {
                    "category": "practical",
                    "key": "insurance_provider",
                    "value": "Star Health",
                    "explicit": True,
                    "quote": "I have Star Health",
                },  # never said: becomes 0.6 inference
                {
                    "category": "practical",
                    "key": "accessibility_needs",
                    "value": "diabetic",
                    "explicit": True,
                    "quote": "x",
                },  # clinical: rejected
                {"category": "doctor", "key": "favourite_snack", "value": "x"},  # unknown key
            ],
            "notes": ["uses a wheelchair", "takes 500 mg metformin"],
        }
    )
    small = FakeChatModel(script=[reply])
    async with chat.runtime.deps.sessions() as s:
        emit_conversation_ended(
            s,
            {
                "patient_id": state["patient_id"],
                "channel_id": chat.channel,
                "phone": chat.phone,
                "thread_id": state["thread_id"],
                "started_at": (utcnow() - timedelta(hours=1)).isoformat(),
            },
        )
        await s.commit()
    await dispatch(chat, small)
    assert "Patient: Evenings always suit me better" in str(small.calls[0][0].content)
    memory = chat.runtime.deps.memory
    assert memory is not None
    prefs = {p.key: p for p in await memory.list_preferences(chat.world.asha)}
    assert set(prefs) == {"preferred_time_window", "insurance_provider"}
    assert prefs["preferred_time_window"].source == "EXPLICIT"
    assert prefs["insurance_provider"].source == "INFERRED"
    assert prefs["insurance_provider"].confidence == 0.6
    assert await memory.list_notes(chat.world.asha) == ["uses a wheelchair"]


async def test_dependant_uses_her_own_profile(chat: Chat) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    mom = await deps.patients.add_dependant(chat.world.asha, name="Sunita Verma", relation="mother")
    await deps.memory.set_explicit(
        chat.world.asha,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(chat.world.sharma)},
        {"specialty": "cardiology"},
        actor="t",
    )
    await deps.memory.set_explicit(
        mom.patient.id,
        "doctor",
        "preferred_doctor",
        {"doctor_id": str(chat.world.nair)},
        {"specialty": "cardiology"},
        actor="t",
    )
    chat.llm.push(
        ai_calls(tool_call("select_family_member", {"relation_or_name": "my mother"})),
        ai_calls(tool_call("search_doctors", {"specialty": "cardiology"})),
        lambda msgs: "First: " + doctors_in(msgs)[0],
    )
    sent = await chat.say("book a cardiologist for my mother")
    assert sent[-1].body == "First: Dr. Priya Nair"
    chat.llm.push(
        ai_calls(tool_call("search_doctors", {"specialty": "cardiology"})),
        lambda msgs: "First: " + doctors_in(msgs)[0],
    )
    await chat.say("what about for her?")
    assert "Dr. Priya Nair" in str(chat.llm.calls[-1][0].content)  # her profile in the prompt
    assert "Dr. Anil Sharma" not in str(chat.llm.calls[-1][0].content).split("Rules:")[0]


async def test_fourth_booking_reinforces_once_and_cancellation_does_not(chat: Chat) -> None:
    await consented(chat)
    deps, w = chat.runtime.deps, chat.world
    booked = []
    for day in range(4):
        hold = await deps.appointments.hold(w.sharma, w.at(day, 18), hospital_scope=None)
        booked.append(
            await deps.appointments.book(
                action_id=new_id(),
                patient_id=w.asha,
                booked_by=w.asha,
                doctor_id=w.sharma,
                slot_start=w.at(day, 18),
                lock_token=hold.token,
                hospital_scope=None,
            )
        )
    await deps.appointments.cancel(
        action_id=new_id(), appointment_id=booked[0].id, actor_id=w.asha, hospital_scope=None
    )
    await dispatch(chat)
    assert deps.memory is not None
    prefs = {p.key: p for p in await deps.memory.list_preferences(w.asha)}
    # booking 1 was cancelled before inference ran, so bookings 2-4 make the rule; nothing more
    assert prefs["preferred_doctor"].confidence == 0.8


async def test_extractor_rejects_short_quotes_and_never_overrides_explicit(chat: Chat) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    await deps.memory.set_explicit(
        chat.world.asha, "timing", "preferred_time_window", "morning", actor="t"
    )
    chat.llm.script = ["Sure."]
    chat.llm.repeat_last = True
    await chat.say("yes")
    await chat.say("Evenings always suit me better")
    state = await chat.state()
    reply = json.dumps(
        {
            "preferences": [
                {
                    "category": "timing",
                    "key": "preferred_time_window",
                    "value": "evening",
                    "explicit": True,
                    "quote": "Evenings always suit me better",
                },
                {
                    "category": "practical",
                    "key": "payment_mode",
                    "value": "cash",
                    "explicit": True,
                    "quote": "yes",
                },
            ],
            "notes": [],
        }
    )
    async with deps.sessions() as s:
        emit_conversation_ended(
            s,
            {
                "patient_id": state["patient_id"],
                "channel_id": chat.channel,
                "phone": chat.phone,
                "thread_id": state["thread_id"],
                "started_at": None,
            },
        )
        await s.commit()
    await dispatch(chat, FakeChatModel(script=[reply]))
    prefs = {p.key: p for p in await deps.memory.list_preferences(chat.world.asha)}
    assert prefs["preferred_time_window"].value["label"] == "morning"  # patient's choice stays
    assert prefs["payment_mode"].source == "INFERRED"  # one-word quote is not "explicit"


async def test_forget_is_not_undone_by_later_extraction(chat: Chat) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    chat.llm.script = ["Sure."]
    chat.llm.repeat_last = True
    await chat.say("I always want evenings please")
    state = await chat.state()
    await deps.memory.forget(chat.world.asha, "all_preferences", actor="t")
    reply = json.dumps(
        {
            "preferences": [
                {
                    "category": "timing",
                    "key": "preferred_time_window",
                    "value": "evening",
                    "explicit": True,
                    "quote": "I always want evenings please",
                }
            ],
            "notes": [],
        }
    )
    small = FakeChatModel(script=[reply])
    async with deps.sessions() as s:
        emit_conversation_ended(
            s,
            {
                "patient_id": state["patient_id"],
                "channel_id": chat.channel,
                "phone": chat.phone,
                "thread_id": state["thread_id"],
                "started_at": (utcnow() - timedelta(hours=1)).isoformat(),
            },
        )
        await s.commit()
    await dispatch(chat, small)
    assert small.calls == []  # nothing said since the forget: the model is not even asked
    assert await deps.memory.list_preferences(chat.world.asha) == []


async def test_conversation_about_a_dependant_is_not_extracted_into_the_guardian(
    chat: Chat,
) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    await deps.patients.add_dependant(chat.world.asha, name="Sunita", relation="mother")
    chat.llm.push(
        ai_calls(tool_call("select_family_member", {"relation_or_name": "mother"})), "ok", "ok"
    )
    await chat.say("for my mother")
    await chat.say("she always needs a wheelchair and mornings")
    async with deps.sessions() as s:
        job = await s.scalar(select(ScheduledJob))
    assert job is not None and job.payload is not None and job.payload["about_others"] is True
    small = FakeChatModel(script=['{"preferences": [], "notes": ["needs a wheelchair"]}'])
    async with deps.sessions() as s:
        emit_conversation_ended(s, dict(job.payload))
        await s.commit()
    await dispatch(chat, small)
    assert small.calls == []
    assert deps.memory is not None and await deps.memory.list_notes(chat.world.asha) == []


async def test_withdrawing_consent_by_button_erases_memory(chat: Chat) -> None:
    await consented(chat)
    deps = chat.runtime.deps
    assert deps.memory is not None
    await deps.memory.set_explicit(
        chat.world.asha, "timing", "preferred_time_window", "evening", actor="t"
    )
    await chat.tap("CONSENT:NO")
    async with deps.sessions() as s:
        assert await s.scalar(select(PatientPreference)) is None
        actions = list(await s.scalars(select(AuditLog.action)))
    assert "memory.consent_withdrawn" in actions


async def test_booking_for_mother_records_her_as_patient(chat: Chat) -> None:
    """PRD 12: appointment patient_id = mother, booked_by = user."""
    from app.appointments.models import Appointment
    from app.appointments.service import encode_slot_id

    await consented(chat)
    mom = await chat.runtime.deps.patients.add_dependant(
        chat.world.asha, name="Sunita Verma", relation="mother"
    )
    chat.llm.push(
        ai_calls(tool_call("select_family_member", {"relation_or_name": "my mother"})),
        ai_calls(
            tool_call(
                "book_appointment",
                {"slot_id": encode_slot_id(chat.world.nair, chat.world.at(0, 9))},
            )
        ),
    )
    sent = await chat.say("book Dr Nair 9am tomorrow for my mother")
    chat.llm.push("Booked for her.")
    await chat.tap(sent[-1].buttons[0][0])
    async with chat.runtime.deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.patient_id == mom.patient.id
    assert appt.booked_by == chat.world.asha
