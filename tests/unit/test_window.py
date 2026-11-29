"""Turn-based working memory: turns are kept or folded whole (docs/decisions.md)."""

from __future__ import annotations

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from app.agent.window import (
    build_window,
    human_turn_count,
    messages_to_fold,
    render_transcript,
    split_turns,
)


def turn(i: int, *, tool_result: str = "ok") -> list[AnyMessage]:
    """A booking-like turn: 4 messages, the pattern that made raw message counts misleading."""
    return [
        HumanMessage(f"user {i}", id=f"h{i}"),
        AIMessage("", tool_calls=[{"name": "t", "args": {"i": i}, "id": f"c{i}"}], id=f"a{i}"),
        ToolMessage(tool_result, tool_call_id=f"c{i}", id=f"t{i}"),
        AIMessage(f"reply {i}", id=f"r{i}"),
    ]


def convo(n: int, **kw: str) -> list[AnyMessage]:
    return [m for i in range(n) for m in turn(i, **kw)]


def test_split_turns_starts_at_each_human_message() -> None:
    turns = split_turns(convo(3))
    assert [len(t) for t in turns] == [4, 4, 4]
    assert all(isinstance(t[0], HumanMessage) for t in turns)


def test_prefix_before_first_human_is_its_own_turn() -> None:
    msgs: list[AnyMessage] = [AIMessage("welcome", id="w"), *turn(0)]
    assert [len(t) for t in split_turns(msgs)] == [1, 4]


def test_nothing_folds_until_threshold() -> None:
    assert messages_to_fold(convo(10), keep_turns=8, summarize_after=10) == []


def test_fold_takes_whole_old_turns_only() -> None:
    msgs = convo(11)
    fold = messages_to_fold(msgs, keep_turns=8, summarize_after=10)
    assert [m.id for m in fold] == [m.id for m in convo(3)]
    kept = [m for m in msgs if m.id not in {f.id for f in fold}]
    assert human_turn_count(kept) == 8 and isinstance(kept[0], HumanMessage)
    # every kept tool result still has its call
    call_ids = {c["id"] for m in kept if isinstance(m, AIMessage) for c in m.tool_calls}
    assert all(m.tool_call_id in call_ids for m in kept if isinstance(m, ToolMessage))


def test_window_keeps_last_turns_and_compacts_old_tool_results() -> None:
    msgs = convo(5, tool_result="x" * 1000)
    win = build_window(msgs, keep_turns=3, token_budget=100_000, full_tool_turns=2)
    assert human_turn_count(win) == 3 and win[0].content == "user 2"
    tool_lens = [len(str(m.content)) for m in win if isinstance(m, ToolMessage)]
    assert tool_lens[0] < 400 and tool_lens[1:] == [1000, 1000]
    assert len(str(msgs[2].content)) == 1000  # state itself is untouched


def test_token_ceiling_drops_oldest_turns_but_keeps_current() -> None:
    msgs = convo(6, tool_result="y" * 4000)
    win = build_window(msgs, keep_turns=8, token_budget=1500, full_tool_turns=8)
    assert win[-1].content == "reply 5"
    assert 1 <= human_turn_count(win) < 6
    huge = build_window(convo(1, tool_result="z" * 100_000), keep_turns=8, token_budget=10)
    assert human_turn_count(huge) == 1  # the current turn is never dropped


def test_render_transcript_mentions_tools_briefly() -> None:
    text = render_transcript(turn(0))
    assert (
        "Patient: user 0" in text and "(assistant used t" in text and "Assistant: reply 0" in text
    )
