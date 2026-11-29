"""StateGraph wiring (PRD 4.4), with the confirm step split in two (see nodes/confirm.py).

START -> ingest -> safety -> load_context -> agent -> {tools | confirm | respond}
tools -> {confirm | agent};  confirm -> {wait_confirm | agent}
wait_confirm (interrupt) -> execute_write -> {safety (patient typed something) | agent}
respond -> post_turn -> END. ingest may END early (consent reply, stale button);
safety ENDs on an emergency."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Checkpointer

from app.agent.deps import AgentDeps
from app.agent.nodes.agent import make_agent
from app.agent.nodes.confirm import make_confirm, make_execute_write, wait_confirm
from app.agent.nodes.context import make_load_context
from app.agent.nodes.ingest import make_ingest
from app.agent.nodes.post_turn import make_post_turn
from app.agent.nodes.respond import make_respond
from app.agent.nodes.safety import make_safety
from app.agent.nodes.tools import make_tools, pending_write_call
from app.agent.state import AgentState
from app.tools.base import ToolKind
from app.tools.registry import ToolRegistry


def build_graph(deps: AgentDeps, registry: ToolRegistry, checkpointer: Checkpointer) -> Any:
    def route_tools(state: AgentState) -> str:
        msgs = state.get("messages", [])
        last = msgs[-1] if msgs else None
        if not isinstance(last, AIMessage) or not last.tool_calls:
            return "respond"
        kinds = [getattr(registry.get(c["name"]), "kind", None) for c in last.tool_calls]
        if len(kinds) == 1 and kinds[0] == ToolKind.WRITE:
            return "confirm"
        return "tools"  # reads (and safe writes) first; a write waits for confirm

    def after_tools(state: AgentState) -> str:
        return "confirm" if pending_write_call(state.get("messages", []), registry) else "agent"

    def after_confirm(state: AgentState) -> str:
        return "wait_confirm" if state.get("pending_action_id") else "agent"

    def after_execute(state: AgentState) -> str:
        if state.get("pending_action_id"):
            return "wait_confirm"  # e.g. a consent tap arrived; keep waiting for Confirm
        msgs = state.get("messages", [])
        return "safety" if msgs and isinstance(msgs[-1], HumanMessage) else "agent"

    # LangGraph's add_node overloads infer Never for async callables; the builder is held as
    # Any so mypy checks the node factories (typed as Node) instead of these registrations.
    g: Any = StateGraph(AgentState)
    g.add_node("ingest", make_ingest(deps, registry))
    g.add_node("safety", make_safety(deps))
    g.add_node("load_context", make_load_context(deps))
    g.add_node("agent", make_agent(deps, registry))
    g.add_node("tools", make_tools(deps, registry))
    g.add_node("confirm", make_confirm(deps, registry))
    g.add_node("wait_confirm", wait_confirm)
    g.add_node("execute_write", make_execute_write(deps, registry))
    g.add_node("respond", make_respond(deps))
    g.add_node("post_turn", make_post_turn(deps))

    g.add_edge(START, "ingest")
    g.add_conditional_edges("ingest", lambda s: END if s.get("end_turn") else "safety")
    g.add_conditional_edges("safety", lambda s: END if s.get("handoff") else "load_context")
    g.add_edge("load_context", "agent")
    g.add_conditional_edges(
        "agent", route_tools, {"tools": "tools", "confirm": "confirm", "respond": "respond"}
    )
    g.add_conditional_edges("tools", after_tools, {"confirm": "confirm", "agent": "agent"})
    g.add_conditional_edges(
        "confirm", after_confirm, {"wait_confirm": "wait_confirm", "agent": "agent"}
    )
    g.add_edge("wait_confirm", "execute_write")
    g.add_conditional_edges(
        "execute_write",
        after_execute,
        {"safety": "safety", "agent": "agent", "wait_confirm": "wait_confirm"},
    )
    g.add_edge("respond", "post_turn")
    g.add_edge("post_turn", END)
    return g.compile(checkpointer=checkpointer)
