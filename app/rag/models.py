"""Hospital FAQ document chunks for retrieval."""

from __future__ import annotations

import uuid

from pgvector.sqlalchemy import Vector
from sqlalchemy import ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import EMBEDDING_DIM, Base, CreatedAt, UUIDPrimaryKey


class DocChunk(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "doc_chunks"
    __table_args__ = (
        Index("ix_doc_chunks_hospital", "hospital_id"),
        Index(
            "ix_doc_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    hospital_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("hospitals.id"))
    source_title: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
