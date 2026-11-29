"""update_preference (no-confirm), get_my_preferences (read), forget_my_data (confirmed)."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agent.nodes.ingest import CONSENT_BUTTONS, CONSENT_PROMPT
from app.errors import ConsentRequired, NotFound, ValidationFailed
from app.memory.keys import normalize_scope
from app.memory.merge import Action
from app.memory.service import MemoryService
from app.tools.base import AgentTool, Prepared, ToolContext, ToolKind, ToolOutput, as_json


def _memory(ctx: ToolContext) -> MemoryService:
    if ctx.deps.memory is None:
        raise RuntimeError("memory tools registered without a MemoryService")
    return ctx.deps.memory


class UpdatePreference(AgentTool):
    name = "update_preference"
    kind = ToolKind.SAFE_WRITE
    description = (
        "Save a lasting preference the patient states ('I always want Dr. Sharma for heart "
        "checkups', 'evenings work best'). Not for one-off requests. Saved for the person you "
        "are acting for. Keys: doctor: preferred_doctor/avoided_doctor ({doctor_id} from "
        "search_doctors), doctor_gender, doctor_language; hospital: preferred_hospital, "
        "preferred_branch, max_travel_km; treatment: ongoing_treatment, consultation_mode, "
        "follow_up_cycle_days; timing: preferred_days, preferred_time_window "
        "(morning/afternoon/evening or {start,end}), avoid_times; communication: language, "
        "reminder_lead_hours, waitlist_auto_offers; practical: insurance_provider, payment_mode, "
        "accessibility_needs. Use scope {specialty} when it applies to one specialty. Never "
        "store symptoms, diagnoses or medicines."
    )

    class Args(BaseModel):
        category: Literal["doctor", "hospital", "treatment", "timing", "communication", "practical"]
        key: str
        value: Any
        scope: dict[str, str] | None = Field(None, description='e.g. {"specialty": "cardiology"}')

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        memory = _memory(ctx)
        subject = ctx.subject_id
        try:
            decision = await memory.set_explicit(
                subject,
                args.category,
                args.key,
                args.value,
                args.scope,
                actor=f"patient:{ctx.patient_id}",
                thread=ctx.thread_id,
            )
        except ConsentRequired:
            patient = await ctx.deps.patients.get(ctx.patient_id)
            if patient.memory_consent is None:
                await ctx.deps.wa.send_buttons(
                    ctx.channel_id, ctx.phone, CONSENT_PROMPT, CONSENT_BUTTONS
                )
                tell = "Ask them to tap Yes on the message above if they'd like you to remember it."
            else:
                tell = "They chose not to have preferences remembered, so it was not saved."
            return ToolOutput(as_json({"status": "not_saved", "tell_patient": tell}))
        prefs = await memory.list_preferences(subject, min_confidence=0)
        scope = normalize_scope(args.scope)
        saved = next((p for p in prefs if p.key == args.key and p.scope == scope), None)
        return ToolOutput(
            as_json(
                {
                    "status": "unchanged" if decision.action == Action.SKIP else "saved",
                    "remembered": saved.label if saved else args.key,
                    "tell_patient": "Acknowledge briefly that you'll remember this.",
                }
            )
        )


class GetMyPreferences(AgentTool):
    name = "get_my_preferences"
    kind = ToolKind.READ
    description = (
        "What you remember about the person you're acting for: saved preferences (with id, "
        "source and confidence) and notes. Use for 'what do you remember about me?' and to "
        "find the preference_id before forget_my_data."
    )

    class Args(BaseModel):
        pass

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        memory = _memory(ctx)
        subject = ctx.subject_id
        await memory.audit_read(subject, actor=f"patient:{ctx.patient_id}")
        if not await memory.has_consent(subject):
            return ToolOutput(
                as_json(
                    {
                        "preferences": [],
                        "notes": [],
                        "note": "Nothing is remembered: the patient has not agreed to memory.",
                    }
                )
            )
        prefs = await memory.list_preferences(subject)
        return ToolOutput(
            as_json(
                {
                    "preferences": [
                        {
                            "preference_id": str(p.id),
                            "label": p.label,
                            "source": p.source.value,
                            "confidence": round(p.confidence, 2),
                        }
                        for p in prefs
                    ],
                    "notes": await memory.list_notes(subject),
                }
            )
        )


class ForgetMyData(AgentTool):
    name = "forget_my_data"
    kind = ToolKind.WRITE
    description = (
        "Delete remembered data after the patient asks you to forget it. scope: "
        "'preference:<preference_id>' (one item, id from get_my_preferences), "
        "'all_preferences', or 'everything' (preferences and notes). The system confirms."
    )

    class Args(BaseModel):
        scope: str = Field(..., max_length=60)

    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        memory = _memory(ctx)
        scope = args.scope.strip()
        subject = ctx.subject_id
        whose = "your" if subject == ctx.patient_id else "your family member's"
        if scope.startswith("preference:"):
            try:
                pref = await memory.get_preference(uuid.UUID(scope.split(":", 1)[1]))
            except ValueError as exc:
                raise ValidationFailed("Use a preference id from get_my_preferences.") from exc
            family = await ctx.deps.patients.family_ids(ctx.patient_id)
            if pref is None or pref.patient_id not in family:
                raise NotFound("I couldn't find that preference.")
            subject = pref.patient_id
            summary = f"Please confirm: forget {pref.label}?"
        elif scope == "all_preferences":
            summary = f"Please confirm: forget all {whose} saved preferences?"
        elif scope == "everything":
            summary = (
                f"Please confirm: delete everything I remember about "
                f"{'you' if subject == ctx.patient_id else 'your family member'} "
                "(preferences and notes)?"
            )
        else:
            raise ValidationFailed("scope must be preference:<id>, all_preferences or everything.")
        return Prepared(summary=summary, args={"scope": scope, "patient_id": str(subject)})

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        subject = uuid.UUID(args["patient_id"])
        if not await ctx.deps.patients.can_act_for(ctx.patient_id, subject):
            raise NotFound("I couldn't find that preference.")
        counts = await _memory(ctx).forget(
            subject, args["scope"], actor=f"patient:{ctx.patient_id}", thread=ctx.thread_id
        )
        return ToolOutput(
            as_json(
                {
                    "status": "forgotten",
                    **counts,
                    "tell_patient": "Confirm that it has been forgotten.",
                }
            )
        )


MEMORY_TOOLS: tuple[type[AgentTool], ...] = (UpdatePreference, GetMyPreferences, ForgetMyData)
TOOLS = MEMORY_TOOLS
