from __future__ import annotations

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Base


async def test_every_model_table_exists(db_session: AsyncSession) -> None:
    rows = await db_session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    in_db = {r[0] for r in rows}
    missing = set(Base.metadata.tables) - in_db
    assert not missing, f"tables missing after migration: {missing}"


async def test_pgvector_extension_installed(db_session: AsyncSession) -> None:
    ext = await db_session.scalar(text("SELECT extname FROM pg_extension WHERE extname = 'vector'"))
    assert ext == "vector"


async def test_active_slot_index_is_partial_unique(db_session: AsyncSession) -> None:
    indexdef = await db_session.scalar(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_active_slot'")
    )
    assert indexdef is not None
    assert "UNIQUE" in indexdef
    assert "WHERE" in indexdef and "HELD" in indexdef and "CONFIRMED" in indexdef


async def test_redis_reachable(redis_client: Redis) -> None:
    assert await redis_client.ping()


# --------------------------------------------------------------------------- PRD 8.1 defaults


async def test_orm_defaults_match_prd_column_defaults(db_session: AsyncSession) -> None:
    """Rows created through the ORM get the PRD 8.1 defaults."""
    from app.admin.models import HandoffTicket
    from app.hospitals.models import Doctor, Hospital
    from app.memory.models import PatientPreference
    from app.patients.models import Patient
    from app.scheduler.models import ScheduledJob

    hospital = Hospital(name="H", adapter_type="mock")
    db_session.add(hospital)
    await db_session.flush()
    patient = Patient(phone="+910000000000")
    doctor = Doctor(hospital_id=hospital.id, external_id="D")
    db_session.add_all([patient, doctor])
    await db_session.flush()
    pref = PatientPreference(
        patient_id=patient.id,
        category="doctor",
        key="k",
        value="v",
        source="EXPLICIT",
        confidence=1.0,
    )
    job = ScheduledJob(type="reminder")
    ticket = HandoffTicket(hospital_id=hospital.id, patient_id=patient.id)
    db_session.add_all([pref, job, ticket])
    await db_session.flush()
    for row in (hospital, patient, doctor, pref, job, ticket):
        await db_session.refresh(row)

    assert hospital.timezone == "Asia/Kolkata"
    assert patient.preferred_language == "en"
    assert doctor.active is True
    assert (pref.scope, pref.evidence_count) == ({}, 1)
    assert (job.status, job.attempts) == ("PENDING", 0)
    assert ticket.status == "OPEN"


PRD_SERVER_DEFAULTS = [
    ("hospitals", "timezone"),
    ("doctors", "active"),
    ("patients", "preferred_language"),
    ("patient_preferences", "scope"),
    ("patient_preferences", "evidence_count"),
    ("scheduled_jobs", "status"),
    ("scheduled_jobs", "attempts"),
    ("handoff_tickets", "status"),
]


async def test_prd_column_defaults_exist_at_database_level(db_session: AsyncSession) -> None:
    rows = await db_session.execute(
        text(
            "SELECT table_name, column_name, column_default FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        )
    )
    defaults = {(r.table_name, r.column_name): r.column_default for r in rows}
    missing = [col for col in PRD_SERVER_DEFAULTS if defaults.get(col) is None]
    assert missing == []
