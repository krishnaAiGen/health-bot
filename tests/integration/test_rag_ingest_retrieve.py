"""Phase 8: document ingest (PDF / MD / HTML -> chunks -> doc_chunks) and hospital-scoped
retrieval (PRD 7.5)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import ValidationFailed
from app.memory.embeddings import HashEmbeddings
from app.rag.ingest import (
    DocumentIngestor,
    chunk_text,
    detect_format,
    estimate_tokens,
    extract_text,
    html_to_text,
    markdown_to_text,
)
from app.rag.models import DocChunk
from app.rag.retrieve import Retriever, hospital_chunks_query
from tests.helpers import World

OPD_DOC = (
    "OPD timings: Monday to Saturday, 9 AM to 5 PM. The OPD is closed on Sundays and public "
    "holidays. Registration counter opens at 8:30 AM."
)
OTHER_OPD_DOC = "OPD timings: Monday to Friday, 7 AM to 11 AM only. Weekend OPD by appointment."


def minimal_pdf(body: str) -> bytes:
    """A one-page PDF with a text stream pypdf can extract (no PDF writer dependency)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({body}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def ingestor(sessions: async_sessionmaker[AsyncSession], **kw: int) -> DocumentIngestor:
    return DocumentIngestor(sessions, HashEmbeddings(), **kw)


def retriever(sessions: async_sessionmaker[AsyncSession], **kw: float) -> Retriever:
    return Retriever(sessions, HashEmbeddings(), **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- text + chunks


def test_chunks_are_about_800_tokens_with_100_overlap() -> None:
    words = [f"w{i:04d}" for i in range(3000)]  # 5 chars -> 2 tokens + 1 space = 3 each
    chunks = chunk_text(" ".join(words), max_tokens=800, overlap_tokens=100)
    assert len(chunks) > 3
    for c in chunks:
        assert sum(estimate_tokens(w) + 1 for w in c.split()) <= 800
    first, second = chunks[0].split(), chunks[1].split()
    overlap = len(first) - first.index(second[0])
    assert 30 <= overlap <= 34  # ~100 tokens of 3 each
    assert first[-overlap:] == second[:overlap]
    # Nothing lost: every word appears, in order, across the chunks.
    seen = []
    for c in chunks:
        for w in c.split():
            if not seen or w > seen[-1]:
                seen.append(w)
    assert seen == words


def test_short_text_is_one_chunk_and_empty_is_none() -> None:
    assert chunk_text("hello world") == ["hello world"]
    assert chunk_text("   \n ") == []
    with pytest.raises(ValueError):
        chunk_text("x", max_tokens=100, overlap_tokens=100)


def test_html_markdown_and_pdf_extraction() -> None:
    html = (
        "<html><head><title>x</title><style>.a{}</style></head><body><h1>OPD</h1>"
        "<script>alert(1)</script><p>Mon&ndash;Sat 9&nbsp;AM</p><ul><li>Lab</li></ul></body>"
    )
    assert html_to_text(html) == "OPD\n\nMon\u2013Sat 9\u00a0AM\n\nLab"
    md = "# Timings\n\n**OPD** opens at [9 AM](http://x). ![map](m.png)\n> note"
    assert markdown_to_text(md) == "Timings\n\nOPD opens at 9 AM. map\nnote"
    assert "OPD timings 9 to 5" in extract_text(minimal_pdf("OPD timings 9 to 5"), "pdf")
    with pytest.raises(ValidationFailed):
        extract_text(b"not a pdf", "pdf")
    with pytest.raises(ValidationFailed):
        extract_text(b"\xff\xfe\x00bad", "md")


def test_format_detection() -> None:
    assert detect_format("faq.PDF", None) == "pdf"
    assert detect_format("faq.htm", None) == "html"
    assert detect_format("upload", "text/markdown; charset=utf-8") == "md"
    with pytest.raises(ValidationFailed):
        detect_format("faq.docx", "application/octet-stream")


# --------------------------------------------------------------------------- ingest


async def _chunks(sessions: async_sessionmaker[AsyncSession], hospital_id: uuid.UUID) -> list[str]:
    async with sessions() as s:
        rows = await s.scalars(
            select(DocChunk.source_title).where(DocChunk.hospital_id == hospital_id)
        )
        return list(rows)


async def test_ingest_writes_chunks_and_reupload_replaces_by_title(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    ing = ingestor(sessions, chunk_tokens=60, overlap_tokens=10)
    long_doc = " ".join(f"line{i} of the visitor policy." for i in range(60))
    first = await ing.ingest_text(world.hospital_id, "Visitor Policy", long_doc)
    assert first.chunks > 1 and first.replaced == 0
    opd = await ing.ingest_bytes(
        world.hospital_id, "OPD Timings", OPD_DOC.encode(), filename="opd.md"
    )
    assert sorted(set(await _chunks(sessions, world.hospital_id))) == [
        "OPD Timings",
        "Visitor Policy",
    ]

    again = await ing.ingest_text(world.hospital_id, "  Visitor   Policy ", "Visitors 4 to 7 PM.")
    assert again.chunks == 1 and again.replaced == first.chunks
    titles = await _chunks(sessions, world.hospital_id)
    assert titles.count("Visitor Policy") == 1
    assert titles.count("OPD Timings") == opd.chunks  # other titles untouched

    async with sessions() as s:
        row = await s.scalar(select(DocChunk).where(DocChunk.source_title == "Visitor Policy"))
    assert row is not None and row.embedding is not None and len(row.embedding) == 1536
    assert row.content == "Visitors 4 to 7 PM."


async def test_same_title_in_another_hospital_is_untouched(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    ing = ingestor(sessions)
    await ing.ingest_text(world.hospital_id, "OPD Timings", OPD_DOC)
    await ing.ingest_text(world.other_hospital_id, "OPD Timings", OTHER_OPD_DOC)
    await ing.ingest_text(world.hospital_id, "OPD Timings", OPD_DOC + " Updated.")
    assert await _chunks(sessions, world.other_hospital_id) == ["OPD Timings"]


async def test_ingest_rejects_empty_documents_and_titles(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    ing = ingestor(sessions)
    with pytest.raises(ValidationFailed):
        await ing.ingest_text(world.hospital_id, "Empty", "   ")
    with pytest.raises(ValidationFailed):
        await ing.ingest_text(world.hospital_id, "  ", OPD_DOC)


async def test_delete_document(sessions: async_sessionmaker[AsyncSession], world: World) -> None:
    ing = ingestor(sessions)
    await ing.ingest_text(world.hospital_id, "OPD Timings", OPD_DOC)
    assert await ing.delete_document(world.hospital_id, "OPD Timings") == 1
    assert await _chunks(sessions, world.hospital_id) == []


# --------------------------------------------------------------------------- retrieval


async def test_retrieval_is_scoped_to_one_hospital(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    ing = ingestor(sessions)
    await ing.ingest_text(world.hospital_id, "OPD Timings", OPD_DOC)
    await ing.ingest_text(world.hospital_id, "Parking", "Free basement parking for visitors.")
    await ing.ingest_text(world.other_hospital_id, "Cauvery OPD", OTHER_OPD_DOC)

    mine = await retriever(sessions).search(world.hospital_id, "What are OPD timings?")
    assert [c.source_title for c in mine] == ["OPD Timings"]
    assert mine[0].content == OPD_DOC and 0.3 <= mine[0].score <= 1.0

    theirs = await retriever(sessions).search(world.other_hospital_id, "What are OPD timings?")
    assert [c.source_title for c in theirs] == ["Cauvery OPD"]


async def test_low_scores_and_blank_questions_return_nothing(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    await ingestor(sessions).ingest_text(world.hospital_id, "OPD Timings", OPD_DOC)
    r = retriever(sessions)
    assert await r.search(world.hospital_id, "Do you accept bitcoin payments?") == []
    assert await r.search(world.hospital_id, "   ") == []
    # Threshold 0 keeps whatever is closest; top_k caps the result.
    assert len(await retriever(sessions, min_score=0.0).search(world.hospital_id, "bitcoin")) == 1


async def test_hnsw_post_filtering_cannot_drop_this_hospitals_chunks(
    sessions: async_sessionmaker[AsyncSession], world: World
) -> None:
    """400 near-duplicate chunks of another hospital sit closer to the query than this
    hospital's only chunk. An HNSW scan with a post-filter (ef_search=40) would return none of
    ours; the exact per-hospital scan must still find it and never return theirs."""
    emb = HashEmbeddings()
    question = "What are OPD timings?"
    async with sessions() as s:
        texts = [f"What are OPD timings? decoy{i} filler{i % 7}" for i in range(400)]
        s.add_all(
            DocChunk(
                hospital_id=world.other_hospital_id,
                source_title=f"Other {i}",
                content="decoy",
                embedding=vec,
            )
            for i, vec in enumerate(await emb.aembed_documents(texts))
        )
        await s.commit()
    await ingestor(sessions).ingest_text(world.hospital_id, "OPD Timings", OPD_DOC)

    found = await retriever(sessions).search(world.hospital_id, question)
    assert [c.source_title for c in found] == ["OPD Timings"]

    # The plan reads this hospital's rows (btree or seq scan), never the global HNSW index.
    vec = await emb.aembed_query(question)
    async with sessions() as s:
        conn = await s.connection()
        await conn.exec_driver_sql("SET LOCAL enable_seqscan = off")  # tempt the planner

        def explain(_c: Any, _cur: Any, statement: str, params: Any, *_: Any) -> Any:
            return "EXPLAIN " + statement, params

        event.listen(conn.sync_connection, "before_cursor_execute", explain, retval=True)
        try:
            result = await conn.execute(hospital_chunks_query(world.hospital_id, vec, 5))
            plan = [str(r[0]) for r in result]
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", explain)
    plan_text = "\n".join(plan)

    # Control: the naive filtered ORDER BY ... LIMIT does use HNSW here and loses our chunk.
    async with sessions() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        await s.execute(text("SET LOCAL enable_sort = off"))  # as with a large table
        naive = (
            await s.scalars(
                select(DocChunk.source_title)
                .where(DocChunk.hospital_id == world.hospital_id)
                .order_by(DocChunk.embedding.cosine_distance(vec))
                .limit(5)
            )
        ).all()
    assert naive == []
    assert "ix_doc_chunks_embedding" not in plan_text
    assert "CTE Scan" in plan_text or "scoped" in plan_text


async def test_top_k_and_ordering(sessions: async_sessionmaker[AsyncSession], world: World) -> None:
    ing = ingestor(sessions)
    for i in range(8):
        await ing.ingest_text(world.hospital_id, f"OPD note {i}", OPD_DOC + f" Note {i}.")
    found = await retriever(sessions, top_k=5).search(world.hospital_id, "OPD timings")
    assert len(found) == 5
    assert [c.score for c in found] == sorted((c.score for c in found), reverse=True)
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(DocChunk)) == 8
