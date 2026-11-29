"""load_context: patient, hospital, upcoming appointments, profile and memory notes."""

from __future__ import annotations

import uuid
from typing import Any

from app.agent.deps import AgentDeps
from app.agent.state import AgentState, Node
from app.tools.appointment_tools import appt_json


def make_load_context(deps: AgentDeps) -> Node:
    async def load_context(state: AgentState) -> dict[str, Any]:
        patient_id = uuid.UUID(state["patient_id"])
        patient = await deps.patients.get(patient_id)
        hospital_id = uuid.UUID(state["hospital_id"]) if state.get("hospital_id") else None
        hospital: dict[str, Any] | None = None
        if hospital_id:
            h = await deps.directory.get_hospital(hospital_id)
            hospital = {
                "id": str(h.id),
                "name": h.name,
                "timezone": h.timezone,
                "emergency_number": h.emergency_number,
            }
        upcoming = await deps.appointments.list_upcoming(patient_id, hospital_scope=hospital_id)
        subject_id = patient_id
        reset: dict[str, Any] = {}
        if state.get("acting_for_id"):
            candidate = uuid.UUID(state["acting_for_id"])
            if await deps.patients.can_act_for(patient_id, candidate):
                subject_id = candidate
            else:  # the guardian link was removed since it was chosen
                reset = {"acting_for_id": None, "acting_for_name": None}
        profile: list[dict[str, Any]] = []
        memories: list[str] = []
        if deps.memory is not None:
            text = (state.get("inbound") or {}).get("text") or ""
            profile = await deps.memory.prompt_profile(subject_id)
            memories = await deps.memory.relevant_notes(subject_id, text)
        return {
            "patient": {
                "name": patient.name,
                "preferred_language": patient.preferred_language,
                "memory_consent": patient.memory_consent,
            },
            "hospital": hospital,
            "upcoming": [appt_json(a) for a in upcoming[:5]],
            "profile": profile,
            "memories": memories,
            **reset,
        }

    return load_context
