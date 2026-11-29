"""Long-term memory: personalization profile, its history and semantic notes."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import EMBEDDING_DIM, Base, CreatedAt, UpdatedAt, UUIDPrimaryKey
from app.enums import status_enum

__all__ = [
    "EMBEDDING_DIM",
    "MemoryNote",
    "PatientPreference",
    "PatientPreferenceHistory",
    "PreferenceSource",
]


class PreferenceSource(enum.StrEnum):
    EXPLICIT = "EXPLICIT"
    INFERRED = "INFERRED"


class PatientPreference(UUIDPrimaryKey, CreatedAt, UpdatedAt, Base):
    __tablename__ = "patient_preferences"
    __table_args__ = (
        UniqueConstraint("patient_id", "category", "key", "scope", name="uq_patient_preference"),
    )

    patient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[object] = mapped_column(JSONB, nullable=False)
    scope: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    source: Mapped[PreferenceSource] = mapped_column(
        status_enum(PreferenceSource, "preference_source"), nullable=False
    )
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    evidence_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    last_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PatientPreferenceHistory(UUIDPrimaryKey, Base):
    __tablename__ = "patient_preference_history"

    preference_id: Mapped[uuid.UUID | None] = mapped_column()
    # FK so erasure removes old/new values too; preference_id stays loose (row may be gone).
    patient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE")
    )
    old_value: Mapped[object | None] = mapped_column(JSONB)
    new_value: Mapped[object | None] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(Text)
    conversation_thread: Mapped[str | None] = mapped_column(Text)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class MemoryNote(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "memory_notes"
    __table_args__ = (
        Index(
            "ix_memory_notes_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    patient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE"), nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    confidence: Mapped[float | None] = mapped_column(Float)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
