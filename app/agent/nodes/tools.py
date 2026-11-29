"""tools: run read and safe-write calls; leave the first write call for `confirm`.

PRD 4.4: if an AIMessage holds several tool calls, reads run first and only one write is
confirmed per turn; other writes get a ToolMessage asking to propose them one at a time."""

from __future__ import annotations

from typing import Any

import structlog
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage

from app.agent.deps import AgentDeps
from app.agent.state import AgentState, Node
from app.errors import DomainError
from app.tools.base import ToolContext, ToolKind, as_json, error_content
from app.tools.registry import ToolRegistry

log = structlog.get_logger(__name__)

ONE_WRITE_AT_A_TIME = as_json(
    {
        "error": "Only one change can be confirmed at a time. Propose this one after the patient "
        "answers the current confirmation."
    }
)


def last_ai(messages: list[AnyMessage]) -> AIMessage | None:
    for m in reversed(messages):
        if isinstance(m, AIMessage):
            return m
    return None


def unanswered_calls(messages: list[AnyMessage]) -> list[dict[str, Any]]:
    ai = last_ai(messages)
    if ai is None:
        return []
    idx = max(i for i, m in enumerate(messages) if m is ai)
    answered = {m.tool_call_id for m in messages[idx + 1 :] if isinstance(m, ToolMessage)}
    return [dict(c) for c in ai.tool_calls if c["id"] not in answered]


def pending_write_call(messages: list[AnyMessage], registry: ToolRegistry) -> dict[str, Any] | None:
    for c in unanswered_calls(messages):
        tool = registry.get(c["name"])
        if tool is not None and tool.kind == ToolKind.WRITE:
            return c
    return None


def make_tools(deps: AgentDeps, registry: ToolRegistry) -> Node:
    async def tools(state: AgentState) -> dict[str, Any]:
        out: list[ToolMessage] = []
        updates: dict[str, Any] = {}
        write_kept = False
        for call in unanswered_calls(state.get("messages", [])):
            tool = registry.get(call["name"])
            if tool is None:
                out.append(
                    ToolMessage(
                        as_json({"error": f"Unknown tool {call['name']}."}),
                        tool_call_id=call["id"],
                        status="error",
                    )
                )
                continue
            if tool.kind == ToolKind.WRITE:
                if not write_kept:
                    write_kept = True  # confirm handles it
                else:
                    out.append(
                        ToolMessage(ONE_WRITE_AT_A_TIME, tool_call_id=call["id"], status="error")
                    )
                continue
            ctx = ToolContext.from_state({**state, **updates}, deps)
            try:
                result = await tool.run(ctx, tool.parse(call["args"]))
            except Exception as exc:
                if not isinstance(exc, DomainError):
                    log.exception("tool_failed", tool=tool.name)
                out.append(ToolMessage(error_content(exc), tool_call_id=call["id"], status="error"))
                continue
            out.append(ToolMessage(result.content, tool_call_id=call["id"]))
            updates.update(result.state)
        return {"messages": out, **updates}

    return tools
