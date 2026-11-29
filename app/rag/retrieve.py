"""FAQ retrieval (PRD 7.5): top-k chunks by cosine distance, for exactly one hospital.

Why an exact scan instead of the HNSW index
-------------------------------------------
`ORDER BY embedding <=> :q LIMIT k` with `WHERE hospital_id = :h` lets Postgres use the
global HNSW index and filter *afterwards*: the index returns its `hnsw.ef_search` (40) nearest
chunks across all hospitals and only then drops the other hospitals' rows, so a hospital whose
chunks are not among the global top 40 gets fewer than k results, or none. We instead select
this hospital's rows through the btree index `ix_doc_chunks_hospital` inside a MATERIALIZED
CTE (an optimisation fence the planner cannot push the ORDER BY through) and rank them
exactly. A hospital's FAQ corpus is a few hundred chunks, so the exact scan costs well under
a millisecond of distance maths and can never leak or drop rows. If a hospital ever has tens
of thousands of chunks, switch to `SET LOCAL hnsw.iterative_scan = strict_order` (pgvector
>= 0.8) on the plain query; see docs/decisions/phase-8-rag-handoff.md."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.rag.models import DocChunk


@dataclass(frozen=True)
class RetrievedChunk:
    id: uuid.UUID
    source_title: str
    content: str
    score: float  # cosine similarity, 1 - cosine distance


def hospital_chunks_query(hospital_id: uuid.UUID, vec: list[float], k: int) -> Any:
    distance = DocChunk.embedding.cosine_distance(vec).label("distance")
    scoped = (
        select(DocChunk.id, DocChunk.source_title, DocChunk.content, distance)
        .where(DocChunk.hospital_id == hospital_id, DocChunk.embedding.is_not(None))
        .cte("scoped")
        .prefix_with("MATERIALIZED")
    )
    return select(scoped).order_by(scoped.c.distance, scoped.c.id).limit(k)


class Retriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embeddings: Any,
        *,
        top_k: int = 5,
        min_score: float = 0.3,
    ) -> None:
        self._sessions = sessions
        self._embeddings = embeddings
        self.top_k = top_k
        self.min_score = min_score

    async def search(
        self, hospital_id: uuid.UUID, question: str, *, k: int | None = None
    ) -> list[RetrievedChunk]:
        """Up to k chunks of `hospital_id` whose similarity is at least `min_score`, best first.

        An empty list means "no usable information": the caller says so and offers a human."""
        question = question.strip()
        if not question:
            return []
        vec = await self._embeddings.aembed_query(question)
        async with self._sessions() as s:
            rows = (await s.execute(hospital_chunks_query(hospital_id, vec, k or self.top_k))).all()
        out = []
        for r in rows:
            score = 1.0 - float(r.distance)
            if score >= self.min_score:
                out.append(RetrievedChunk(r.id, r.source_title or "", r.content or "", score))
        return out
