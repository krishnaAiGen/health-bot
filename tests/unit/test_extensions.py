"""Extension points used by parallel phases."""

from __future__ import annotations

from app.extensions import collect, payload_handlers, routers, tool_classes
from app.tools.memory_tools import TOOLS


def test_missing_modules_are_skipped_and_present_ones_collected() -> None:
    assert collect(("app.does_not_exist", "app.tools.memory_tools"), "TOOLS") == [TOOLS]
    assert set(TOOLS) <= set(tool_classes())
    assert isinstance(routers(), list)
    assert isinstance(payload_handlers(), dict)


def test_scheduler_registry_registers_earlier_job_types() -> None:
    from unittest.mock import MagicMock

    from app.scheduler.jobs import handler_for, registered_types
    from app.scheduler.registry import register_all

    register_all(MagicMock())
    assert {
        "appointment.reconcile_held",
        "appointment.complete_reschedule",
        "conversation.ended",
    } <= registered_types()
    assert handler_for("nope") is None
