"""safety: emergencies short-circuit before any LLM call; medical-advice requests get a note."""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.messages import AIMessage

from app.agent.deps import AgentDeps
from app.agent.safety import (
    EMERGENCY_REPLY,
    MEDICAL_ADVICE_NOTE,
    is_emergency,
    wants_medical_advice,
)
from app.agent.state import AgentState, Node


def make_safety(deps: AgentDeps) -> Node:
    async def safety(state: AgentState) -> dict[str, Any]:
        text = (state.get("inbound") or {}).get("text") or ""
        if is_emergency(text):
            number = deps.settings.default_emergency_number
            hospital_id = state.get("hospital_id")
            if hospital_id:
                number = (
                    await deps.directory.get_hospital(uuid.UUID(hospital_id))
                ).emergency_number or number
            body = EMERGENCY_REPLY.format(number=number)
            await deps.wa.send_text(state["channel_id"], state["phone"], body)
            await deps.handoffs.open_ticket(
                hospital_id=uuid.UUID(hospital_id) if hospital_id else None,
                patient_id=uuid.UUID(state["patient_id"]),
                thread_id=state["thread_id"],
                reason="emergency keywords detected",
            )
            return {"handoff": True, "messages": [AIMessage(content=body)]}
        if wants_medical_advice(text):
            return {"safety_note": MEDICAL_ADVICE_NOTE}
        return {}

    return safety
