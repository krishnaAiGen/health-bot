"""Turn-based working memory (docs/decisions.md).

A turn is one patient message plus everything the agent did in response (tool calls, tool
results, replies). Turns are kept or folded whole, so a tool call is never separated from its
result (OpenAI-compatible APIs reject that).

- State: when more than `summarize_after` turns exist, the oldest turns beyond `keep_turns`
  are folded into the rolling summary and removed from state.
- Prompt: the last `keep_turns` turns verbatim; tool results older than `full_tool_turns`
  turns are shortened; a token ceiling drops the oldest turns from the prompt only."""

from __future__ import annotations

import json
from collections.abc import Sequence

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

COMPACT_TOOL_CHARS = 300


def split_turns(messages: Sequence[AnyMessage]) -> list[list[AnyMessage]]:
    """Turns start at each HumanMessage. Messages before the first one form a prefix turn."""
    turns: list[list[AnyMessage]] = []
    for m in messages:
        if isinstance(m, HumanMessage) or not turns:
            turns.append([m])
        else:
            turns[-1].append(m)
    return turns


def human_turn_count(messages: Sequence[AnyMessage]) -> int:
    return sum(1 for m in messages if isinstance(m, HumanMessage))


def messages_to_fold(
    messages: Sequence[AnyMessage], *, keep_turns: int, summarize_after: int
) -> list[AnyMessage]:
    """Messages to fold into the summary now (empty until the threshold is crossed)."""
    if human_turn_count(messages) <= summarize_after:
        return []
    turns = split_turns(messages)
    old = turns[:-keep_turns] if keep_turns else turns
    return [m for t in old for m in t]


def _text(m: AnyMessage) -> str:
    c = m.content
    if isinstance(c, str):
        return c
    parts = []
    for p in c:
        if isinstance(p, str):
            parts.append(p)
        elif isinstance(p, dict) and p.get("type") == "text":
            parts.append(str(p.get("text", "")))
    return "".join(parts)


def estimate_tokens(m: AnyMessage) -> int:
    n = len(_text(m))
    if isinstance(m, AIMessage) and m.tool_calls:
        n += len(json.dumps([c["args"] for c in m.tool_calls], default=str))
    return n // 4 + 4


def _compact(m: AnyMessage) -> AnyMessage:
    if isinstance(m, ToolMessage):
        text = _text(m)
        if len(text) > COMPACT_TOOL_CHARS:
            return m.model_copy(update={"content": text[:COMPACT_TOOL_CHARS] + "…(older result)"})
    return m


def build_window(
    messages: Sequence[AnyMessage],
    *,
    keep_turns: int,
    token_budget: int,
    full_tool_turns: int = 2,
) -> list[AnyMessage]:
    turns = [t for t in split_turns(messages) if isinstance(t[0], HumanMessage)]
    turns = turns[-keep_turns:]
    cut = len(turns) - full_tool_turns
    turns = [[_compact(m) for m in t] if i < cut else list(t) for i, t in enumerate(turns)]
    while len(turns) > 1 and sum(estimate_tokens(m) for t in turns for m in t) > token_budget:
        turns.pop(0)  # oldest first; the current turn always stays
    return [m for t in turns for m in t]


def render_transcript(messages: Sequence[AnyMessage]) -> str:
    """Plain lines for the summarizer. Tool calls appear as short notes."""
    lines = []
    for m in messages:
        if isinstance(m, HumanMessage):
            lines.append(f"Patient: {_text(m)}")
        elif isinstance(m, AIMessage):
            if _text(m):
                lines.append(f"Assistant: {_text(m)}")
            for c in m.tool_calls:
                lines.append(f"(assistant used {c['name']} {json.dumps(c['args'], default=str)})")
        elif isinstance(m, ToolMessage):
            lines.append(f"(result: {_text(m)[:COMPACT_TOOL_CHARS]})")
    return "\n".join(lines)


message_text = _text
