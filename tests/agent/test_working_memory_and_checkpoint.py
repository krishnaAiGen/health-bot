"""Rolling summary in post_turn, Postgres checkpointer resume, and other node edge cases."""

from __future__ import annotations

from datetime import timedelta

from langchain_core.messages import BaseMessage, HumanMessage
from sqlalchemy import select, update

from app.agent.llm import FakeChatModel, ai_calls, tool_call
from app.agent.runtime import build_deps, build_runtime, postgres_checkpointer
from app.agent.window import human_turn_count
from app.appointments.models import Appointment, AppointmentStatus, PendingAction
from app.appointments.service import encode_slot_id
from app.channel.fake_client import FakeWhatsAppClient
from app.channel.models import MessageLog
from app.db import utcnow
from tests.agent.conftest import Chat, last_tool, make_settings


async def consented(chat: Chat) -> None:
    await chat.runtime.deps.patients.set_consent(chat.world.asha, True)


async def test_old_turns_fold_into_summary_and_stay_in_message_log(chat: Chat) -> None:
    await consented(chat)
    settings = chat.runtime.deps.settings
    total = settings.agent_summarize_after_turns + 1
    chat.llm.script = ["ok"]
    chat.llm.repeat_last = True
    chat.small.push("Patient asked about cardiology slots.")
    for i in range(total):
        await chat.say(f"message {i}")
    state = await chat.state()
    assert state["summary"] == "Patient asked about cardiology slots."
    assert human_turn_count(state["messages"]) == settings.agent_keep_turns
    assert state["messages"][0].content == f"message {total - settings.agent_keep_turns}"
    # the summarizer saw whole turns only, and the summary reaches the next prompt
    prompt = str(chat.small.calls[0][0].content)
    assert "Patient: message 0" in prompt and "Assistant: ok" in prompt
    await chat.say("one more")
    assert "Patient asked about cardiology slots." in str(chat.llm.calls[-1][0].content)
    # nothing is lost: the full transcript is in message_log
    async with chat.runtime.deps.sessions() as s:
        inbound = list(await s.scalars(select(MessageLog).where(MessageLog.direction == "inbound")))
    assert len(inbound) == total + 1


async def test_summary_failure_keeps_messages(chat: Chat) -> None:
    await consented(chat)
    chat.llm.script = ["ok"]
    chat.llm.repeat_last = True

    def boom(_: list[BaseMessage]) -> str:
        raise RuntimeError("small model down")

    chat.small.script = [boom]
    chat.small.repeat_last = True
    n = chat.runtime.deps.settings.agent_summarize_after_turns + 1
    for i in range(n):
        await chat.say(f"m{i}")
    state = await chat.state()
    assert human_turn_count(state["messages"]) == n and not state.get("summary")


async def test_no_trim_while_confirmation_is_pending(chat: Chat) -> None:
    await consented(chat)
    chat.llm.script = ["ok"]
    chat.llm.repeat_last = True
    for i in range(chat.runtime.deps.settings.agent_summarize_after_turns):
        await chat.say(f"m{i}")
    chat.llm.script = [
        ai_calls(
            tool_call(
                "book_appointment",
                {"slot_id": encode_slot_id(chat.world.sharma, chat.world.at(0, 17))},
            )
        )
    ]
    chat.llm.repeat_last = False
    chat.llm._pos = 0
    await chat.say("book 5pm")
    assert await chat.paused()
    assert chat.small.calls == []


async def test_expired_confirmation_is_not_executed(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(
        ai_calls(
            tool_call(
                "book_appointment",
                {"slot_id": encode_slot_id(chat.world.sharma, chat.world.at(0, 17))},
            )
        )
    )
    sent = await chat.say("book 5pm")
    async with chat.runtime.deps.sessions() as s:
        await s.execute(update(PendingAction).values(expires_at=utcnow() - timedelta(seconds=1)))
        await s.commit()
    chat.llm.push(lambda msgs: last_tool(msgs)["error"])
    sent = await chat.tap(sent[0].buttons[0][0])
    assert "expired" in sent[-1].body
    async with chat.runtime.deps.sessions() as s:
        assert await s.scalar(select(Appointment)) is None
        action = await s.scalar(select(PendingAction))
    assert action is not None and action.status == "EXPIRED"


async def test_long_reply_is_split_for_whatsapp(chat: Chat) -> None:
    await consented(chat)
    chat.llm.push(("word " * 2000).strip())
    sent = await chat.say("tell me everything")
    assert len(sent) == 3 and all(len(m.body) <= 4096 for m in sent)


async def test_llm_failure_gets_a_polite_reply(chat: Chat) -> None:
    await consented(chat)

    def boom(_: list[BaseMessage]) -> str:
        raise RuntimeError("provider 500")

    chat.llm.push(boom)
    sent = await chat.say("hello")
    assert "trouble" in sent[-1].body


async def test_postgres_checkpointer_resumes_after_restart(chat: Chat) -> None:
    """A confirmation paused in one process is resumed by a fresh runtime (new process)."""
    await consented(chat)
    deps = chat.runtime.deps
    settings = make_settings()
    slot_id = encode_slot_id(chat.world.sharma, chat.world.at(0, 17))
    async with postgres_checkpointer(settings) as saver:
        llm1, wa1 = (
            FakeChatModel(script=[ai_calls(tool_call("book_appointment", {"slot_id": slot_id}))]),
            FakeWhatsAppClient(),
        )
        rt1 = build_runtime(
            build_deps(
                settings, deps.sessions, deps.redis, wa=wa1, llm=llm1, small_llm=FakeChatModel()
            ),
            saver,
        )
        c1 = Chat(rt1, llm1, FakeChatModel(), wa1, chat.world)
        sent = await c1.say("book 5pm")
        confirm = sent[0].buttons[0][0]
    async with postgres_checkpointer(settings) as saver2:
        llm2, wa2 = FakeChatModel(script=["Booked!"]), FakeWhatsAppClient()
        rt2 = build_runtime(
            build_deps(
                settings, deps.sessions, deps.redis, wa=wa2, llm=llm2, small_llm=FakeChatModel()
            ),
            saver2,
        )
        c2 = Chat(rt2, llm2, FakeChatModel(), wa2, chat.world)
        assert await c2.paused()
        sent = await c2.tap(confirm)
        assert sent[-1].body == "Booked!"
    async with deps.sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.status == AppointmentStatus.CONFIRMED


async def test_concurrent_messages_on_one_thread_run_one_at_a_time(chat: Chat) -> None:
    import asyncio

    await consented(chat)
    chat.llm.script = ["a", "b"]
    await asyncio.gather(chat.say("one"), chat.say("two"))
    state = await chat.state()
    humans = [m.content for m in state["messages"] if isinstance(m, HumanMessage)]
    assert sorted(humans) == ["one", "two"] and len(state["messages"]) == 4


async def test_unsupported_message_type(chat: Chat) -> None:
    from app.agent.runner import new_message_id
    from app.channel.normalize import InboundMessage

    chat.wa.drain()
    await chat.runtime.runner.handle(
        InboundMessage(
            message_id=new_message_id(),
            channel_id=chat.channel,
            phone=chat.phone,
            type="unsupported",
        )
    )
    assert "only read text" in chat.wa.drain()[0].body
    assert chat.llm.calls == []
