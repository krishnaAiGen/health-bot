"""Register the memory workers on the event bus (domain-workers process, PRD 11.1)."""

from __future__ import annotations

from typing import Any

from app.appointments.service import AppointmentService
from app.channel.message_log import MessageLogger
from app.events.bus import InProcessEventBus
from app.events.envelope import APPOINTMENT_EVENTS, CONVERSATION_ENDED, CONVERSATION_EVENTS
from app.memory.extractor import MemoryExtractor
from app.memory.inference import INFERENCE_EVENTS, InferenceWorker
from app.memory.service import MemoryService


def register(
    bus: InProcessEventBus,
    memory: MemoryService,
    small_llm: Any,
    message_log: MessageLogger,
    appointments: AppointmentService,
) -> None:
    extractor = MemoryExtractor(small_llm, memory, message_log)
    inference = InferenceWorker(memory, appointments, bus.sessions)
    bus.subscribe(
        CONVERSATION_EVENTS, extractor.consumer, extractor.handle, types={CONVERSATION_ENDED}
    )
    bus.subscribe(
        APPOINTMENT_EVENTS, inference.consumer, inference.handle, types=set(INFERENCE_EVENTS)
    )
