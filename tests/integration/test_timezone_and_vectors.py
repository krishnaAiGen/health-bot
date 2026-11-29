"""Time and embedding storage guarantees (PRD 8: timestamptz in UTC, vector(1536))."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.models import Appointment
from app.memory.models import EMBEDDING_DIM, MemoryNote
from app.rag.models import DocChunk

if TYPE_CHECKING:
    from tests.conftest import RowFactory

IST = ZoneInfo("Asia/Kolkata")


async def test_no_column_in_the_schema_is_a_naive_timestamp(db_session: AsyncSession) -> None:
    rows = await db_session.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND data_type = 'timestamp without time zone'"
        )
    )
    assert rows.all() == []


async def test_appointment_slot_columns_are_timestamptz(db_session: AsyncSession) -> None:
    rows = await db_session.execute(
        text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = 'appointments' AND column_name IN ('slot_start', 'slot_end')"
        )
    )
    assert dict(rows.all()) == {
        "slot_start": "timestamp with time zone",
        "slot_end": "timestamp with time zone",
    }


async def test_aware_utc_datetime_round_trips_unchanged(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    start = datetime(2026, 12, 1, 3, 30, 15, 123456, tzinfo=UTC)
    doctor = await factory.doctor()
    appt = await factory.appointment(doctor=doctor, slot_start=start)
    db_session.expunge_all()

    row = await db_session.get_one(Appointment, appt.id)
    assert row.slot_start == start
    assert row.slot_start.tzinfo is not None
    assert row.slot_start.utcoffset() == timedelta(0)


async def test_aware_non_utc_datetime_is_stored_as_the_same_instant(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    local_nine = datetime(2026, 12, 1, 9, 0, tzinfo=IST)
    doctor = await factory.doctor()
    appt = await factory.appointment(doctor=doctor, slot_start=local_nine)
    db_session.expunge_all()

    row = await db_session.get_one(Appointment, appt.id)
    assert row.slot_start == local_nine
    assert row.slot_start.astimezone(UTC) == datetime(2026, 12, 1, 3, 30, tzinfo=UTC)


async def test_server_default_timestamps_are_timezone_aware(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    hospital = await factory.hospital()
    await db_session.refresh(hospital)
    assert hospital.created_at.tzinfo is not None
    assert abs(hospital.created_at - datetime.now(UTC)) < timedelta(minutes=5)


async def test_display_time_converts_via_hospital_timezone(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    """Stored UTC 03:30 is 09:00 at an Asia/Kolkata hospital (PRD 8 header)."""
    hospital = await factory.hospital(timezone="Asia/Kolkata")
    doctor = await factory.doctor(hospital)
    appt = await factory.appointment(
        doctor=doctor, slot_start=datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    )
    local = await db_session.scalar(
        text(
            "SELECT a.slot_start AT TIME ZONE h.timezone FROM appointments a "
            "JOIN hospitals h ON h.id = a.hospital_id WHERE a.id = :id"
        ),
        {"id": appt.id},
    )
    assert local == datetime(2026, 12, 1, 9, 0)


# --------------------------------------------------------------------------- pgvector


def _unit_vector(hot: int) -> list[float]:
    vec = [0.0] * EMBEDDING_DIM
    vec[hot] = 1.0
    return vec


async def test_memory_note_embedding_round_trips_1536_dims(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    vec = [((i * 7919) % 1000) / 1000.0 for i in range(EMBEDDING_DIM)]
    note = MemoryNote(patient_id=patient.id, text="anxious about blood tests", embedding=vec)
    db_session.add(note)
    await db_session.flush()
    db_session.expunge_all()

    row = await db_session.get_one(MemoryNote, note.id)
    assert row.embedding is not None
    stored = [float(x) for x in row.embedding]
    assert len(stored) == EMBEDDING_DIM
    assert stored == pytest.approx(vec, abs=1e-6)


async def test_doc_chunk_embedding_round_trips_1536_dims(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    hospital = await factory.hospital()
    vec = _unit_vector(5)
    chunk = DocChunk(hospital_id=hospital.id, source_title="OPD", content="9-5", embedding=vec)
    db_session.add(chunk)
    await db_session.flush()
    db_session.expunge_all()

    row = await db_session.get_one(DocChunk, chunk.id)
    assert row.embedding is not None
    assert [float(x) for x in row.embedding] == vec


async def test_memory_note_embedding_rejects_wrong_dimension(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    db_session.add(MemoryNote(patient_id=patient.id, text="short", embedding=[1.0, 0.0, 0.0]))
    with pytest.raises(DBAPIError, match="1536"):
        await db_session.flush()


async def test_cosine_distance_query_returns_nearest_note_first(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    near = MemoryNote(patient_id=patient.id, text="near", embedding=_unit_vector(1))
    far = MemoryNote(patient_id=patient.id, text="far", embedding=_unit_vector(2))
    db_session.add_all([far, near])
    await db_session.flush()

    query = _unit_vector(1)
    query[2] = 0.1  # slightly towards "far", but still closest to "near"
    rows = await db_session.scalars(
        select(MemoryNote.text).order_by(MemoryNote.embedding.cosine_distance(query))
    )
    assert list(rows) == ["near", "far"]
