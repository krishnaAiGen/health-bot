"""post_turn: fold old turns into the rolling summary and record metrics.

`conversation.ended` is debounced by the runner after every turn (also turns that end at an
interrupt, in ingest or in safety), not here."""

from __future__ import annotations

from typing import Any

import structlog
from langchain_core.messages import HumanMessage, RemoveMessage
from prometheus_client import Counter

from app.agent.deps import AgentDeps
from app.agent.prompts import SUMMARY_PROMPT
from app.agent.state import AgentState, Node
from app.agent.window import message_text, messages_to_fold, render_transcript

log = structlog.get_logger(__name__)

AGENT_TURNS = Counter("agent_turns_total", "Completed agent turns", ["handoff"])
SUMMARY_FOLDS = Counter("agent_summary_folds_total", "Times old turns were folded into the summary")


async def summarize(llm: Any, summary: str, messages: list[Any]) -> str:
    prompt = SUMMARY_PROMPT.format(
        summary=summary or "none", transcript=render_transcript(messages)
    )
    result = await llm.ainvoke([HumanMessage(content=prompt)])
    text = message_text(result).strip()
    if not text:
        raise ValueError("empty summary")
    return text


def make_post_turn(deps: AgentDeps) -> Node:
    settings = deps.settings

    async def post_turn(state: AgentState) -> dict[str, Any]:
        update: dict[str, Any] = {}
        AGENT_TURNS.labels(handoff=str(bool(state.get("handoff")))).inc()

        if state.get("pending_action_id"):
            return update  # never trim while a confirmation is open
        fold = messages_to_fold(
            state.get("messages", []),
            keep_turns=settings.agent_keep_turns,
            summarize_after=settings.agent_summarize_after_turns,
        )
        if not fold:
            return update
        try:
            new_summary = await summarize(deps.small_llm, state.get("summary") or "", fold)
        except Exception:
            # Keep the messages: losing context is worse than a longer prompt this turn.
            log.warning("summary_failed_keeping_messages", thread_id=state.get("thread_id"))
            return update
        SUMMARY_FOLDS.inc()
        return update | {
            "summary": new_summary,
            "messages": [RemoveMessage(id=m.id) for m in fold if m.id],
        }

    return post_turn
