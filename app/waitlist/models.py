"""Waitlist entries and time-boxed offers."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, CreatedAt, UUIDPrimaryKey
from app.enums import status_enum


class WaitlistEntryStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    FULFILLED = "FULFILLED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class WaitlistOfferStatus(enum.StrEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    EXPIRED = "EXPIRED"


class WaitlistEntry(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "waitlist_entries"
    __table_args__ = (
        # One live entry per current appointment (join is idempotent on it).
        Index(
            "uq_waitlist_active_appointment",
            "appointment_id",
            unique=True,
            postgresql_where="status = 'ACTIVE'",
        ),
        Index("ix_waitlist_entries_doctor_status", "doctor_id", "status", "created_at"),
    )

    patient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE")
    )
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("appointments.id"))
    doctor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("doctors.id"))
    specialty: Mapped[str | None] = mapped_column(Text)
    earliest_date: Mapped[date | None] = mapped_column(Date)
    time_window: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    status: Mapped[WaitlistEntryStatus] = mapped_column(
        status_enum(WaitlistEntryStatus, "waitlist_entry_status"),
        default=WaitlistEntryStatus.ACTIVE,
        server_default=WaitlistEntryStatus.ACTIVE.value,
        nullable=False,
    )


class WaitlistOffer(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "waitlist_offers"
    __table_args__ = (
        # One offer at a time per slot (PRD open question, v1 default).
        Index(
            "uq_waitlist_pending_slot",
            "doctor_id",
            "slot_start",
            unique=True,
            postgresql_where="status = 'PENDING'",
        ),
        Index("ix_waitlist_offers_entry", "entry_id"),
    )

    entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("waitlist_entries.id", ondelete="CASCADE")
    )
    doctor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("doctors.id"))
    slot_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lock_token: Mapped[str | None] = mapped_column(Text)
    status: Mapped[WaitlistOfferStatus] = mapped_column(
        status_enum(WaitlistOfferStatus, "waitlist_offer_status"),
        default=WaitlistOfferStatus.PENDING,
        server_default=WaitlistOfferStatus.PENDING.value,
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    entry: Mapped[WaitlistEntry | None] = relationship(lazy="raise")
