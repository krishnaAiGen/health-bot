"""Builds the RAG ingestor / retriever from settings.

Documents and questions must be embedded by the same model, so both the admin upload path
and the `answer_faq` tool get their embedder from `make_embeddings(settings)`: the configured
OpenRouter model, or the offline hashing embedder when none is configured."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.rag.ingest import DocumentIngestor
from app.rag.retrieve import Retriever


def rag_embeddings(settings: Settings) -> Any:
    from app.memory.embeddings import make_embeddings

    return make_embeddings(settings)


def make_retriever(
    settings: Settings, sessions: async_sessionmaker[AsyncSession], embeddings: Any = None
) -> Retriever:
    return Retriever(
        sessions,
        embeddings if embeddings is not None else rag_embeddings(settings),
        top_k=settings.rag_top_k,
        min_score=settings.rag_min_score,
    )


def make_ingestor(
    settings: Settings, sessions: async_sessionmaker[AsyncSession], embeddings: Any = None
) -> DocumentIngestor:
    return DocumentIngestor(
        sessions,
        embeddings if embeddings is not None else rag_embeddings(settings),
        chunk_tokens=settings.rag_chunk_tokens,
        overlap_tokens=settings.rag_chunk_overlap_tokens,
    )
