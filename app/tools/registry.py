"""Tool registry: READ_TOOLS, WRITE_TOOLS, SAFE_WRITE_TOOLS (PRD 5). route_tools uses these."""

from __future__ import annotations

from collections.abc import Iterable

from app.tools.appointment_tools import (
    BookAppointment,
    CancelAppointment,
    GetAvailableSlots,
    ListHospitals,
    ListMyAppointments,
    RescheduleAppointment,
    SearchDoctors,
)
from app.tools.base import AgentTool, ToolKind
from app.tools.handoff_tools import HandoffToHuman
from app.tools.patient_tools import SelectFamilyMember

CORE_TOOLS: tuple[type[AgentTool], ...] = (
    SearchDoctors,
    GetAvailableSlots,
    ListMyAppointments,
    ListHospitals,
    SelectFamilyMember,
    BookAppointment,
    CancelAppointment,
    RescheduleAppointment,
    HandoffToHuman,
)


class ToolRegistry:
    def __init__(self, tools: Iterable[AgentTool]) -> None:
        self.tools: dict[str, AgentTool] = {}
        for t in tools:
            if t.name in self.tools:
                raise ValueError(f"duplicate tool {t.name}")
            self.tools[t.name] = t

    def get(self, name: str) -> AgentTool | None:
        return self.tools.get(name)

    def names(self, kind: ToolKind) -> frozenset[str]:
        return frozenset(n for n, t in self.tools.items() if t.kind == kind)

    @property
    def read_tools(self) -> frozenset[str]:
        return self.names(ToolKind.READ)

    @property
    def write_tools(self) -> frozenset[str]:
        return self.names(ToolKind.WRITE)

    @property
    def safe_write_tools(self) -> frozenset[str]:
        return self.names(ToolKind.SAFE_WRITE)

    def schemas(self) -> list[dict[str, object]]:
        return [t.schema() for t in self.tools.values()]


def build_registry(extra: Iterable[type[AgentTool]] = ()) -> ToolRegistry:
    return ToolRegistry(cls() for cls in (*CORE_TOOLS, *extra))


_default = build_registry()
READ_TOOLS = _default.read_tools
WRITE_TOOLS = _default.write_tools
SAFE_WRITE_TOOLS = _default.safe_write_tools
