"""Everything nodes and tools need, built once per process (see app/agent/runtime.py)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.service import HandoffService
from app.appointments.pending import PendingActions
from app.appointments.ranking import Profile
from app.appointments.service import AppointmentService
from app.channel.message_log import MessageLogger
from app.channel.whatsapp_client import WhatsAppClient
from app.config import Settings
from app.hospitals.service import Directory
from app.patients.service import PatientService

if TYPE_CHECKING:
    from app.memory.service import MemoryService


@dataclass
class AgentDeps:
    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    wa: WhatsAppClient
    patients: PatientService
    directory: Directory
    appointments: AppointmentService
    pending: PendingActions
    handoffs: HandoffService
    message_log: MessageLogger
    llm: Any  # tool-calling chat model (BaseChatModel)
    small_llm: Any  # summaries, extraction
    memory: MemoryService | None = None

    async def ranking_profile(self, patient_id: uuid.UUID) -> Profile:
        if self.memory is None:
            return Profile.empty()
        return await self.memory.ranking_profile(patient_id)
