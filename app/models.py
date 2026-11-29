"""Imports every module's models so Base.metadata is complete (used by Alembic and tests)."""

from app.admin.models import AuditLog, HandoffTicket
from app.appointments.models import Appointment, PendingAction
from app.channel.models import MessageLog
from app.db import Base
from app.events.models import OutboxEvent, ProcessedEvent
from app.hospitals.models import Channel, Doctor, Hospital, MockSlot
from app.memory.models import MemoryNote, PatientPreference, PatientPreferenceHistory
from app.patients.models import Patient, PatientRelation
from app.rag.models import DocChunk
from app.scheduler.models import ScheduledJob
from app.waitlist.models import WaitlistEntry, WaitlistOffer

__all__ = [
    "Appointment",
    "AuditLog",
    "Base",
    "Channel",
    "DocChunk",
    "Doctor",
    "HandoffTicket",
    "Hospital",
    "MemoryNote",
    "MessageLog",
    "MockSlot",
    "OutboxEvent",
    "Patient",
    "PatientPreference",
    "PatientPreferenceHistory",
    "PatientRelation",
    "PendingAction",
    "ProcessedEvent",
    "ScheduledJob",
    "WaitlistEntry",
    "WaitlistOffer",
]
