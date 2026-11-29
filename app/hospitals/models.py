"""Hospitals, their WhatsApp channels, doctors and the mock schedule."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    ForeignKey,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, CreatedAt, UUIDPrimaryKey


class Hospital(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "hospitals"

    name: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(
        Text, nullable=False, default="Asia/Kolkata", server_default=text("'Asia/Kolkata'")
    )
    adapter_type: Mapped[str] = mapped_column(Text, nullable=False)  # mock | fhir | rest
    adapter_config: Mapped[bytes | None] = mapped_column(LargeBinary)  # encrypted JSON
    emergency_number: Mapped[str | None] = mapped_column(Text)


class Channel(Base):
    """A WhatsApp number. hospital_id NULL = network number serving all hospitals."""

    __tablename__ = "channels"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # Meta phone_number_id
    hospital_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("hospitals.id"))
    display_number: Mapped[str | None] = mapped_column(Text)

    hospital: Mapped[Hospital | None] = relationship(lazy="raise")


class Doctor(UUIDPrimaryKey, Base):
    __tablename__ = "doctors"
    __table_args__ = (UniqueConstraint("hospital_id", "external_id", name="uq_doctor_external"),)

    hospital_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("hospitals.id"), nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    specialty: Mapped[str | None] = mapped_column(Text)
    branch: Mapped[str | None] = mapped_column(Text)
    gender: Mapped[str | None] = mapped_column(Text)
    languages: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    hospital: Mapped[Hospital] = relationship(lazy="raise")


class MockSlot(UUIDPrimaryKey, Base):
    """Fake hospital schedule backing MockAdapter (not part of the domain model)."""

    __tablename__ = "mock_slots"
    __table_args__ = (
        UniqueConstraint("hospital_id", "doctor_external_id", "slot_start", name="uq_mock_slot"),
    )

    hospital_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("hospitals.id"), nullable=False)
    doctor_external_id: Mapped[str] = mapped_column(Text, nullable=False)
    slot_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    slot_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    booked_ref: Mapped[str | None] = mapped_column(Text)  # external_ref once booked
