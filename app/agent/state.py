"""AgentState (PRD 4.2) plus the fields the graph needs to run the confirm flow."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    # Identity (trusted, set by ingest from the channel and phone; never from the LLM)
    thread_id: str
    channel_id: str
    phone: str
    patient_id: str
    acting_for_id: str | None  # dependant being booked for ("my mother")
    acting_for_name: str | None
    hospital_id: str | None  # fixed by channel; None = network number
    # This turn
    inbound: dict[str, Any] | None  # normalized InboundMessage
    end_turn: bool  # ingest handled it without the LLM (consent reply, stale button)
    safety_note: str | None
    steps: int  # ReAct iterations this turn (cap MAX_AGENT_STEPS)
    handoff: bool
    # Context loaded per turn
    patient: dict[str, Any]
    hospital: dict[str, Any] | None
    profile: list[dict[str, Any]]  # personalization profile, conf >= 0.6
    memories: list[str]  # top-k semantic notes for this message
    upcoming: list[dict[str, Any]]
    # Working memory
    summary: str  # rolling summary of turns folded out of the window
    consent_asked: bool
    conversation_about_others: bool  # acted for a dependant: skip transcript extraction
    conversation_started_at: str | None
    # Confirm flow
    pending_action_id: str | None  # write awaiting confirmation
    pending_tool_call_id: str | None
    pending_reply: dict[str, Any] | None  # resume payload from interrupt()


Node = Callable[[AgentState], Awaitable[dict[str, Any]]]
