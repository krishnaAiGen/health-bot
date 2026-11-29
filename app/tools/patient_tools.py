"""select_family_member: who the conversation is acting for."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, Field

from app.patients.service import SELF_WORDS, normalize_relation
from app.tools.base import AgentTool, ToolContext, ToolKind, ToolOutput, as_json


class SelectFamilyMember(AgentTool):
    name = "select_family_member"
    kind = ToolKind.READ
    description = (
        "Switch who you are booking for: 'my mother', a family member's name, or 'myself'. "
        "If the person is new, ask for their full name (and date of birth if they're happy to "
        "share) and call again with `name`."
    )

    class Args(BaseModel):
        relation_or_name: str = Field(..., max_length=80)
        name: str | None = Field(None, max_length=120, description="Full name of a new person")
        date_of_birth: date | None = None

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        text = args.relation_or_name.strip()
        if text.lower() in SELF_WORDS or "myself" in text.lower():
            return ToolOutput(
                as_json({"acting_for": "the patient themselves"}),
                state={"acting_for_id": None, "acting_for_name": None},
            )
        patients = ctx.deps.patients
        matches = await patients.match_dependants(ctx.patient_id, text)
        if len(matches) > 1:
            return ToolOutput(
                as_json(
                    {
                        "status": "ambiguous",
                        "candidates": [m.patient.name for m in matches],
                        "next": "Ask which person they mean.",
                    }
                )
            )
        if not matches and args.name:
            dep = await patients.add_dependant(
                ctx.patient_id,
                name=args.name,
                relation=normalize_relation(text),
                dob=args.date_of_birth,
            )
            matches = [dep]
        if not matches:
            return ToolOutput(
                as_json(
                    {
                        "status": "not_found",
                        "next": "Ask for the person's full name (and date of birth if they're "
                        "happy to share), then call select_family_member again with name.",
                    }
                )
            )
        dep = matches[0]
        return ToolOutput(
            as_json({"acting_for": dep.patient.name, "relation": dep.relation}),
            state={
                "acting_for_id": str(dep.patient.id),
                "acting_for_name": dep.patient.name,
                "conversation_about_others": True,
            },
        )
