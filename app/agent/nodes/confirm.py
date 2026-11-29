"""confirm -> wait_confirm (interrupt) -> execute_write.

`confirm` and `wait_confirm` are separate nodes because LangGraph re-runs a node from the top
when it resumes after interrupt(): keeping the side effects (hold, pending row, buttons) out of
the interrupting node means they happen exactly once."""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import interrupt

from app.agent.deps import AgentDeps
from app.agent.nodes.ingest import CONSENT_NO_REPLY, CONSENT_YES_REPLY
from app.agent.nodes.tools import pending_write_call
from app.agent.state import AgentState, Node
from app.appointments.models import PendingActionStatus
from app.channel.normalize import InboundMessage
from app.errors import DomainError
from app.patients.consent import record_consent
from app.tools.base import ToolContext, as_json, error_content
from app.tools.registry import ToolRegistry

log = structlog.get_logger(__name__)


def make_confirm(deps: AgentDeps, registry: ToolRegistry) -> Node:
    async def confirm(state: AgentState) -> dict[str, Any]:
        call = pending_write_call(state.get("messages", []), registry)
        if call is None:
            return {"pending_action_id": None}
        tool = registry.get(call["name"])
        assert tool is not None
        ctx = ToolContext.from_state(dict(state), deps)
        try:
            prepared = await tool.prepare(ctx, tool.parse(call["args"]))
        except Exception as exc:
            if not isinstance(exc, DomainError):
                log.exception("prepare_failed", tool=tool.name)
            return {
                "pending_action_id": None,
                "messages": [
                    ToolMessage(error_content(exc), tool_call_id=call["id"], status="error")
                ],
            }
        action = await deps.pending.create(
            thread_id=ctx.thread_id,
            patient_id=ctx.patient_id,
            tool_name=tool.name,
            args=prepared.args,
            lock_token=prepared.lock_token,
            ttl_s=deps.settings.pending_action_ttl_s,
        )
        try:
            await deps.wa.send_buttons(
                ctx.channel_id,
                ctx.phone,
                prepared.summary,
                [(f"CONFIRM:{action.id}", "Confirm"), (f"CHANGE:{action.id}", "Change")],
            )
        except Exception:
            # The patient never saw the question: don't keep the slot held for nothing.
            await tool.abandon(ctx, prepared.args, prepared.lock_token)
            await deps.pending.resolve(action.id, PendingActionStatus.EXPIRED)
            raise
        return {"pending_action_id": str(action.id), "pending_tool_call_id": call["id"]}

    return confirm


async def wait_confirm(state: AgentState) -> dict[str, Any]:
    reply = interrupt({"action_id": state.get("pending_action_id")})  # graph pauses here
    return {"pending_reply": reply}


def make_execute_write(deps: AgentDeps, registry: ToolRegistry) -> Node:
    async def execute_write(state: AgentState) -> dict[str, Any]:
        action_id = uuid.UUID(str(state.get("pending_action_id")))
        call_id = str(state.get("pending_tool_call_id"))
        reply = InboundMessage.model_validate(state.get("pending_reply") or {})
        action = await deps.pending.get(action_id)
        ctx = ToolContext.from_state(dict(state), deps)
        clear: dict[str, Any] = {
            "pending_action_id": None,
            "pending_tool_call_id": None,
            "pending_reply": None,
            "inbound": reply.model_dump(mode="json"),
            "steps": 0,  # the patient's reply starts a new step budget
            "safety_note": None,
        }
        await deps.patients.touch_inbound(ctx.patient_id)
        payload = (reply.payload or "").strip()

        if payload.startswith("CONSENT:"):
            # The consent prompt and a Confirm can be on screen together. Record consent and
            # keep waiting for the Confirm / Change answer.
            yes = payload == "CONSENT:YES"
            await record_consent(deps, ctx.patient_id, yes)
            await deps.wa.send_text(
                ctx.channel_id, ctx.phone, CONSENT_YES_REPLY if yes else CONSENT_NO_REPLY
            )
            return {"pending_reply": None}

        tool = registry.get(action.tool_name) if action else None
        if action is None or tool is None:
            content = as_json({"error": "Confirmation lost; ask again."})
            return clear | {
                "messages": [ToolMessage(content, tool_call_id=call_id, status="error")]
            }
        if action.patient_id != ctx.patient_id or action.thread_id != ctx.thread_id:
            await tool.abandon(ctx, action.args, action.lock_token)
            await deps.pending.resolve(action.id, PendingActionStatus.REJECTED)
            content = as_json({"error": "Confirmation lost; ask again."})
            return clear | {
                "messages": [ToolMessage(content, tool_call_id=call_id, status="error")]
            }

        confirmed = payload == f"CONFIRM:{action.id}"
        if confirmed and action.status == PendingActionStatus.PENDING and action.is_expired():
            await tool.abandon(ctx, action.args, action.lock_token)
            await deps.pending.resolve(action.id, PendingActionStatus.EXPIRED)
            content = as_json({"error": "The confirmation expired. Check availability again."})
            return clear | {
                "messages": [ToolMessage(content, tool_call_id=call_id, status="error")]
            }

        if confirmed and (
            await deps.pending.resolve(action.id, PendingActionStatus.CONFIRMED)
            or action.status == PendingActionStatus.CONFIRMED  # replay after a crash: the
            # write is idempotent on action_id, so re-running it returns the first result
        ):
            try:
                result = await tool.execute(
                    ctx, action.args, action_id=action.id, lock_token=action.lock_token
                )
                msg = ToolMessage(result.content, tool_call_id=call_id)
                return clear | result.state | {"messages": [msg]}
            except Exception as exc:
                if not isinstance(exc, DomainError):
                    log.exception("write_failed", tool=tool.name)
                await tool.abandon(ctx, action.args, action.lock_token)
                return clear | {
                    "messages": [
                        ToolMessage(error_content(exc), tool_call_id=call_id, status="error")
                    ]
                }

        # Anything other than Confirm: release the hold and let the agent re-plan.
        await tool.abandon(ctx, action.args, action.lock_token)
        await deps.pending.resolve(action.id, PendingActionStatus.REJECTED)
        said = reply.display_text
        messages: list[Any] = [
            ToolMessage(
                as_json({"status": "not_confirmed", "patient_said": said}),
                tool_call_id=call_id,
            )
        ]
        if reply.text and reply.text.strip():
            messages.append(HumanMessage(content=reply.text.strip()))
        return clear | {"messages": messages}

    return execute_write
