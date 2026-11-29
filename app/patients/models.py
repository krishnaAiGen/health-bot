"""Patient identity, dependants and consent."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, CreatedAt, UUIDPrimaryKey


class Patient(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "patients"

    phone: Mapped[str | None] = mapped_column(Text, unique=True)  # NULL for dependants
    name: Mapped[str | None] = mapped_column(Text)
    dob: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[str | None] = mapped_column(Text)
    preferred_language: Mapped[str] = mapped_column(
        Text, default="en", server_default=text("'en'"), nullable=False
    )
    memory_consent: Mapped[bool | None] = mapped_column(Boolean)  # NULL = not asked yet
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PatientRelation(Base):
    __tablename__ = "patient_relations"

    guardian_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE"), primary_key=True
    )
    dependant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE"), primary_key=True
    )
    relation: Mapped[str | None] = mapped_column(Text)
