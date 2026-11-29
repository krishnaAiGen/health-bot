"""Tool framework for the agent.

Each tool has an LLM-visible argument schema that never contains identity. Identity
(patient_id, acting_for_id, hospital_id, thread) comes from graph state through `ToolContext`.
This gives the same guarantee as LangGraph's InjectedState (PRD 5) while letting the graph run
the confirm / interrupt flow itself."""

from __future__ import annotations

import enum
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from app.errors import DomainError, ValidationFailed

if TYPE_CHECKING:
    from app.agent.deps import AgentDeps


class ToolKind(enum.StrEnum):
    READ = "read"  # runs directly
    WRITE = "write"  # confirmed by the patient via interrupt()
    SAFE_WRITE = "safe_write"  # low-risk, reversible: runs directly


@dataclass(frozen=True)
class ToolContext:
    deps: AgentDeps
    thread_id: str
    channel_id: str
    phone: str
    patient_id: uuid.UUID
    acting_for_id: uuid.UUID | None
    hospital_id: uuid.UUID | None  # fixed by the channel; None = network number
    timezone: str = "Asia/Kolkata"

    @property
    def subject_id(self) -> uuid.UUID:
        """The person the request is about: the dependant being booked for, else the user."""
        return self.acting_for_id or self.patient_id

    @classmethod
    def from_state(cls, state: dict[str, Any], deps: AgentDeps) -> ToolContext:
        hospital = state.get("hospital") or {}
        return cls(
            deps=deps,
            thread_id=state["thread_id"],
            channel_id=state["channel_id"],
            phone=state["phone"],
            patient_id=uuid.UUID(state["patient_id"]),
            acting_for_id=uuid.UUID(state["acting_for_id"]) if state.get("acting_for_id") else None,
            hospital_id=uuid.UUID(state["hospital_id"]) if state.get("hospital_id") else None,
            timezone=hospital.get("timezone") or "Asia/Kolkata",
        )

    def today(self) -> date:
        return datetime.now(UTC).astimezone(ZoneInfo(self.timezone)).date()


@dataclass
class ToolOutput:
    """`content` goes back to the LLM as a ToolMessage; `state` is merged into graph state."""

    content: str
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Prepared:
    """A write tool's proposal: what to ask the patient, and what to run if they confirm.

    `args` are stored in `pending_actions` and include trusted values captured now (for
    example who the booking is for), so a later change of state cannot redirect the write."""

    summary: str
    args: dict[str, Any]
    lock_token: str | None = None


def as_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))


def parse_uuid(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value).strip())
    except ValueError as exc:
        raise ValidationFailed(
            f"That {what} id is not valid; use one from an earlier result."
        ) from exc


def fmt_local(dt: datetime, tz: str) -> str:
    """'Tue 2 Dec, 5:30 PM' in the hospital's timezone."""
    local = dt.astimezone(ZoneInfo(tz))
    return local.strftime("%a %-d %b, %-I:%M %p")


class AgentTool:
    name: ClassVar[str]
    kind: ClassVar[ToolKind]
    description: ClassVar[str]
    Args: ClassVar[type[BaseModel]]

    def schema(self) -> dict[str, Any]:
        params = self.Args.model_json_schema()
        params.pop("title", None)
        for prop in params.get("properties", {}).values():
            prop.pop("title", None)
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": params},
        }

    def parse(self, raw: dict[str, Any]) -> BaseModel:
        try:
            return self.Args.model_validate(raw or {})
        except ValidationError as exc:
            fields = ", ".join(".".join(str(p) for p in e["loc"]) or "args" for e in exc.errors())
            raise ValidationFailed(
                f"Invalid arguments ({fields}). Check the tool's schema."
            ) from exc

    # READ / SAFE_WRITE
    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        raise NotImplementedError

    # WRITE
    async def prepare(self, ctx: ToolContext, args: Any) -> Prepared:
        raise NotImplementedError

    async def execute(
        self,
        ctx: ToolContext,
        args: dict[str, Any],
        *,
        action_id: uuid.UUID,
        lock_token: str | None,
    ) -> ToolOutput:
        raise NotImplementedError

    async def abandon(self, ctx: ToolContext, args: dict[str, Any], lock_token: str | None) -> None:
        """Patient did not confirm: release anything prepare() reserved."""
        return None


def error_content(exc: Exception) -> str:
    """Tool errors the LLM sees. Only DomainError text is shown; anything else is generic."""
    if isinstance(exc, DomainError):
        return as_json({"error": exc.user_message, **(exc.data or {})})
    return as_json({"error": "Something went wrong with that request. Try again or offer a human."})
