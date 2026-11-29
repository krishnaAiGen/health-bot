"""Code review: a helpdesk pause silences the LLM only; taps and the 24 h window still work."""

from __future__ import annotations

from app.admin.pause import pause_bot
from tests.agent.conftest import Chat


async def test_paused_thread_still_records_consent_and_refreshes_window(chat: Chat) -> None:
    await pause_bot(chat.runtime.deps.redis, f"{chat.channel}:{chat.phone}", 600, by="agent-1")
    before = (await chat.runtime.deps.patients.get(chat.world.asha)).last_inbound_at
    sent = await chat.say("hello? anyone there")
    assert sent == [] and chat.llm.calls == []  # free text: the human is replying
    after = (await chat.runtime.deps.patients.get(chat.world.asha)).last_inbound_at
    assert after is not None and (before is None or after > before)
    await chat.tap("CONSENT:YES")  # deterministic tap still handled
    assert (await chat.runtime.deps.patients.get(chat.world.asha)).memory_consent is True
    assert chat.llm.calls == []
