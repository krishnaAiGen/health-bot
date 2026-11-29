"""respond: send the final AI text over WhatsApp (split at 4096 chars)."""

from __future__ import annotations

from typing import Any

from app.agent.deps import AgentDeps
from app.agent.nodes.tools import last_ai
from app.agent.state import AgentState, Node
from app.agent.window import message_text
from app.channel.whatsapp_client import split_text


def make_respond(deps: AgentDeps) -> Node:
    async def respond(state: AgentState) -> dict[str, Any]:
        ai = last_ai(state.get("messages", []))
        text = message_text(ai).strip() if ai else ""
        for chunk in split_text(text):
            await deps.wa.send_text(state["channel_id"], state["phone"], chunk)
        return {}

    return respond
