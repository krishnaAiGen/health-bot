"""Plug-in points so parallel phases add modules instead of editing shared files.

- Tools: a module listed in TOOL_MODULES exposes `TOOLS: tuple[type[AgentTool], ...]`.
- Routers: a module listed in ROUTER_MODULES exposes `router: APIRouter`.
- Inbound button payloads: a module listed in PAYLOAD_MODULES exposes
  `PAYLOAD_HANDLERS: dict[str, PayloadHandler]` keyed by payload prefix (e.g. "OFFER_ACCEPT:").
  `ingest` calls the handler with no LLM involved and ends the turn with its reply.
Modules that don't exist yet are skipped, so a phase lands by creating its module."""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.agent.deps import AgentDeps
    from app.channel.normalize import InboundMessage
    from app.patients.service import PatientView

TOOL_MODULES = (
    "app.tools.memory_tools",  # phase 4
    "app.tools.waitlist_tools",  # phase 6
    "app.tools.faq_tools",  # phase 8
)
ROUTER_MODULES = (
    "app.channel.webhook",  # phase 7
    "app.admin.handoffs",  # phase 8
    "app.admin.routers",  # phase 9
)
PAYLOAD_MODULES = (
    "app.waitlist.payloads",  # phase 6: OFFER_ACCEPT / OFFER_DECLINE
)

# (deps, message, patient) -> text to send back to the patient
PayloadHandler = Callable[["AgentDeps", "InboundMessage", "PatientView"], Awaitable[str]]


def _load(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name == module:
            return None
        raise


def collect(modules: tuple[str, ...], attr: str) -> list[Any]:
    found = []
    for name in modules:
        mod = _load(name)
        if mod is not None and hasattr(mod, attr):
            found.append(getattr(mod, attr))
    return found


def tool_classes() -> tuple[Any, ...]:
    return tuple(cls for tools in collect(TOOL_MODULES, "TOOLS") for cls in tools)


def routers() -> list[Any]:
    return collect(ROUTER_MODULES, "router")


def payload_handlers() -> dict[str, PayloadHandler]:
    merged: dict[str, PayloadHandler] = {}
    for handlers in collect(PAYLOAD_MODULES, "PAYLOAD_HANDLERS"):
        merged.update(handlers)
    return merged
