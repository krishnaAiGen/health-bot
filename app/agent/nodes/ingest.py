"""ingest: resolve the patient, handle consent / stale buttons, repair a crashed turn, start
the turn."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import structlog
from langchain_core.messages import HumanMessage, ToolMessage

from app.agent.deps import AgentDeps
from app.agent.nodes.tools import unanswered_calls
from app.agent.state import AgentState, Node
from app.appointments.models import PendingActionStatus
from app.channel.normalize import InboundMessage
from app.db import utcnow
from app.patients.consent import record_consent
from app.tools.base import ToolContext, as_json
from app.tools.registry import ToolRegistry

log = structlog.get_logger(__name__)

CONSENT_PROMPT = "Can I remember your preferences to make booking faster?"
CONSENT_BUTTONS = [("CONSENT:YES", "Yes"), ("CONSENT:NO", "No")]
CONSENT_YES_REPLY = (
    "Thanks! I'll remember your preferences. You can ask me to forget them any time."
)
CONSENT_NO_REPLY = "No problem. I won't remember your preferences after this chat."
STALE_BUTTON_REPLY = "That request has expired. Tell me what you'd like to do and I'll help."
UNSUPPORTED_REPLY = "I can only read text messages for now. Please type your request."
INTERRUPTED = as_json({"error": "This step was interrupted and did not complete."})


async def _repair(deps: AgentDeps, registry: ToolRegistry, state: AgentState) -> dict[str, Any]:
    """A previous run died mid-graph (crash, recursion limit, send failure): answer its
    dangling tool calls so the provider accepts the history, and drop any half-made
    confirmation, releasing its hold."""
    fix: dict[str, Any] = {}
    dangling = unanswered_calls(state.get("messages", []))
    if dangling:
        fix["messages"] = [
            ToolMessage(INTERRUPTED, tool_call_id=c["id"], status="error") for c in dangling
        ]
    pending = state.get("pending_action_id")
    if pending:
        action = await deps.pending.get(uuid.UUID(pending))
        if action is not None and action.status == PendingActionStatus.PENDING:
            tool = registry.get(action.tool_name)
            if tool is not None and state.get("patient_id"):
                await tool.abandon(
                    ToolContext.from_state(dict(state), deps), action.args, action.lock_token
                )
            await deps.pending.resolve(action.id, PendingActionStatus.EXPIRED)
        fix.update(pending_action_id=None, pending_tool_call_id=None, pending_reply=None)
    if fix:
        log.warning("repaired_interrupted_turn", dangling=len(dangling), pending=bool(pending))
    return fix


def make_ingest(deps: AgentDeps, registry: ToolRegistry) -> Node:
    from app.extensions import payload_handlers as load_payload_handlers

    payload_handlers = load_payload_handlers()

    async def ingest(state: AgentState) -> dict[str, Any]:
        msg = InboundMessage.model_validate(state["inbound"])
        patient, _created = await deps.patients.get_or_create_by_phone(msg.phone)
        now = utcnow()
        idle = timedelta(seconds=deps.settings.conversation_idle_s)
        new_conversation = patient.last_inbound_at is None or now - patient.last_inbound_at > idle
        await deps.patients.touch_inbound(patient.id, now)
        hospital = await deps.directory.hospital_for_channel(msg.channel_id)

        update: dict[str, Any] = {
            "thread_id": msg.thread_id,
            "channel_id": msg.channel_id,
            "phone": msg.phone,
            "patient_id": str(patient.id),
            "hospital_id": str(hospital.id) if hospital else state.get("hospital_id"),
            "steps": 0,
            "handoff": False,
            "end_turn": False,
            "safety_note": None,
            "pending_reply": None,
        }
        update |= await _repair(deps, registry, {**state, **update})  # type: ignore[typeddict-item]
        if new_conversation or not state.get("conversation_started_at"):
            update["conversation_started_at"] = now.isoformat()
            # A new conversation starts acting for the patient again, not last week's dependant.
            update["acting_for_id"] = None
            update["acting_for_name"] = None
            update["conversation_about_others"] = False

        async def reply(text: str) -> dict[str, Any]:
            await deps.wa.send_text(msg.channel_id, msg.phone, text)
            return update | {"end_turn": True}

        payload = (msg.payload or "").strip()
        if payload.startswith("CONSENT:"):
            # Only the button counts as consent: a typed "yes" may be answering anything.
            yes = payload == "CONSENT:YES"
            await record_consent(deps, patient.id, yes)
            return await reply(CONSENT_YES_REPLY if yes else CONSENT_NO_REPLY)
        for prefix, handle_payload in payload_handlers.items():
            if payload.startswith(prefix):  # e.g. waitlist offers: deterministic, no LLM
                return await reply(await handle_payload(deps, msg, patient))
        if payload.startswith(("CONFIRM:", "CHANGE:", "OFFER_")):
            return await reply(STALE_BUTTON_REPLY)  # no confirmation is pending on this thread
        if msg.type == "unsupported":
            return await reply(UNSUPPORTED_REPLY)

        text = (msg.text or "").strip()
        if not text:
            return update | {"end_turn": True}

        update["messages"] = [*update.get("messages", []), HumanMessage(content=text)]
        if patient.memory_consent is None and not state.get("consent_asked"):
            await deps.wa.send_buttons(msg.channel_id, msg.phone, CONSENT_PROMPT, CONSENT_BUTTONS)
            update["consent_asked"] = True
        return update

    return ingest
