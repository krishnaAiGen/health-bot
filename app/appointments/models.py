"""Appointments and writes awaiting patient confirmation."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, CreatedAt, UpdatedAt, UUIDPrimaryKey
from app.enums import status_enum
from app.hospitals.models import Doctor, Hospital
from app.patients.models import Patient


class AppointmentStatus(enum.StrEnum):
    HELD = "HELD"
    CONFIRMED = "CONFIRMED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    RESCHEDULED = "RESCHEDULED"
    NO_SHOW = "NO_SHOW"


ACTIVE_STATUSES: tuple[AppointmentStatus, ...] = (
    AppointmentStatus.HELD,
    AppointmentStatus.CONFIRMED,
)
_ACTIVE_SQL = ",".join(f"'{s.value}'" for s in ACTIVE_STATUSES)


class Appointment(UUIDPrimaryKey, CreatedAt, UpdatedAt, Base):
    __tablename__ = "appointments"
    __table_args__ = (
        # Zero double bookings: one active row per (doctor, slot_start).
        Index(
            "uq_active_slot",
            "doctor_id",
            "slot_start",
            unique=True,
            postgresql_where=f"status IN ({_ACTIVE_SQL})",
        ),
    )

    # Patient rows are never cascaded: erasure anonymises appointments (docs/decisions.md).
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id"), nullable=False)
    booked_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id"), nullable=False)
    doctor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("doctors.id"), nullable=False)
    hospital_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("hospitals.id"), nullable=False)
    slot_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    slot_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[AppointmentStatus] = mapped_column(
        status_enum(AppointmentStatus, "appointment_status"), nullable=False
    )
    external_ref: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    rescheduled_to: Mapped[uuid.UUID | None] = mapped_column()
    action_id: Mapped[uuid.UUID | None] = mapped_column(unique=True)

    patient: Mapped[Patient] = relationship(foreign_keys=[patient_id], lazy="raise")
    booker: Mapped[Patient] = relationship(foreign_keys=[booked_by], lazy="raise")
    doctor: Mapped[Doctor] = relationship(lazy="raise")
    hospital: Mapped[Hospital] = relationship(lazy="raise")


class PendingActionStatus(enum.StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class PendingAction(UUIDPrimaryKey, CreatedAt, Base):
    """A write tool call waiting for the patient to tap Confirm."""

    __tablename__ = "pending_actions"

    thread_id: Mapped[str | None] = mapped_column(Text)
    patient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE")
    )
    tool_name: Mapped[str | None] = mapped_column(Text)
    args: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    lock_token: Mapped[str | None] = mapped_column(Text)
    status: Mapped[PendingActionStatus] = mapped_column(
        status_enum(PendingActionStatus, "pending_action_status"),
        default=PendingActionStatus.PENDING,
        server_default=PendingActionStatus.PENDING.value,
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
