"""POST/GET /admin/hospitals/{hospital_id}/documents: FAQ documents for RAG (PRD 7.5, 9.4).

Included by `app.admin.handoffs.router`, so it needs no entry in app/extensions.py."""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.auth import AdminPrincipal, Role, require_hospital_scope
from app.admin.deps import admin_sessions
from app.admin.service import audit
from app.config import Settings, get_settings
from app.errors import NotFound, ValidationFailed
from app.hospitals.service import Directory
from app.rag.models import DocChunk
from app.rag.service import make_ingestor

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin/hospitals", tags=["admin: documents"])

DocAdmin = Annotated[AdminPrincipal, Depends(require_hospital_scope(Role.HOSPITAL_ADMIN))]
Sessions = Annotated[async_sessionmaker[AsyncSession], Depends(admin_sessions)]


class DocumentOut(BaseModel):
    title: str
    chunks: int
    replaced_chunks: int = 0


async def _read_limited(file: UploadFile, limit: int) -> bytes:
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "document too large")
    return data


@router.post("/{hospital_id}/documents", status_code=status.HTTP_201_CREATED)
async def upload_document(
    hospital_id: uuid.UUID,
    principal: DocAdmin,
    sessions: Sessions,
    settings: Annotated[Settings, Depends(get_settings)],
    file: Annotated[UploadFile, File(description="PDF, Markdown or HTML")],
    title: Annotated[str | None, Form(max_length=200)] = None,
) -> DocumentOut:
    """Upload (or replace, by title) one FAQ document for this hospital."""
    try:
        await Directory(sessions).get_hospital(hospital_id)
    except NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "hospital not found") from exc
    data = await _read_limited(file, settings.rag_max_upload_bytes)
    doc_title = title or (file.filename or "").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    try:
        result = await make_ingestor(settings, sessions).ingest_bytes(
            hospital_id,
            doc_title,
            data,
            filename=file.filename,
            content_type=file.content_type,
        )
    except ValidationFailed as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.user_message) from exc
    async with sessions() as s:
        audit(
            s,
            actor=principal.actor,
            action="document.uploaded",
            entity="hospital",
            entity_id=str(hospital_id),
            payload={
                "title": result.source_title,
                "chunks": result.chunks,
                "replaced": result.replaced,
            },
        )
        await s.commit()
    log.info("document_uploaded", hospital_id=str(hospital_id), chunks=result.chunks)
    return DocumentOut(
        title=result.source_title, chunks=result.chunks, replaced_chunks=result.replaced
    )


@router.get("/{hospital_id}/documents")
async def list_documents(
    hospital_id: uuid.UUID, principal: DocAdmin, sessions: Sessions
) -> list[DocumentOut]:
    async with sessions() as s:
        rows = (
            await s.execute(
                select(DocChunk.source_title, func.count())
                .where(DocChunk.hospital_id == hospital_id)
                .group_by(DocChunk.source_title)
                .order_by(DocChunk.source_title)
            )
        ).all()
    return [DocumentOut(title=t or "", chunks=n) for t, n in rows]
