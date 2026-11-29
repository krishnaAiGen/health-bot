"""agent: one LLM call with tools bound over the system prompt + turn window."""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from langchain_core.messages import AIMessage, SystemMessage

from app.agent.deps import AgentDeps
from app.agent.prompts import build_system_prompt
from app.agent.state import AgentState, Node
from app.agent.window import build_window
from app.tools.registry import ToolRegistry

log = structlog.get_logger(__name__)

STEP_CAP_REPLY = (
    "Sorry, I'm having trouble with this one. I've asked a colleague to help; someone from "
    "the hospital team will reply here soon."
)
LLM_ERROR_REPLY = "Sorry, I'm having trouble right now. Please try again in a minute."


def make_agent(deps: AgentDeps, registry: ToolRegistry) -> Node:
    model = deps.llm.bind_tools(registry.schemas())
    settings = deps.settings

    async def agent(state: AgentState) -> dict[str, Any]:
        steps = state.get("steps", 0) + 1
        if steps > settings.max_agent_steps:
            await deps.handoffs.open_ticket(
                hospital_id=uuid.UUID(state["hospital_id"]) if state.get("hospital_id") else None,
                patient_id=uuid.UUID(state["patient_id"]),
                thread_id=state["thread_id"],
                reason=f"agent step cap ({settings.max_agent_steps}) reached",
            )
            return {
                "steps": steps,
                "handoff": True,
                "messages": [AIMessage(content=STEP_CAP_REPLY)],
            }
        window = build_window(
            state.get("messages", []),
            keep_turns=settings.agent_keep_turns,
            token_budget=settings.agent_prompt_token_budget,
        )
        prompt = [SystemMessage(content=build_system_prompt(dict(state))), *window]
        try:
            ai = await model.ainvoke(prompt)
        except AssertionError:
            raise  # scripted test models fail loudly instead of becoming a polite reply
        except Exception:
            log.exception("llm_call_failed", thread_id=state.get("thread_id"))
            ai = AIMessage(content=LLM_ERROR_REPLY)
        return {"steps": steps, "messages": [ai]}

    return agent
