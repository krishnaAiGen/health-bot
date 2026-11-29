"""handoff_to_human: open a helpdesk ticket (no confirmation needed)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.tools.base import AgentTool, ToolContext, ToolKind, ToolOutput, as_json


class HandoffToHuman(AgentTool):
    name = "handoff_to_human"
    kind = ToolKind.SAFE_WRITE
    description = (
        "Bring in a person from the hospital team: when the patient asks for a human, when "
        "you can't work out what they want after 2 tries, or for anything outside bookings."
    )

    class Args(BaseModel):
        reason: str = Field(..., max_length=300)

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        await ctx.deps.handoffs.open_ticket(
            hospital_id=ctx.hospital_id,
            patient_id=ctx.patient_id,
            thread_id=ctx.thread_id,
            reason=args.reason,
        )
        return ToolOutput(
            as_json({"status": "ticket_created", "tell_patient": "A team member will reply here."}),
            state={"handoff": True},
        )
