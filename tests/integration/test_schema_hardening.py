"""Guarantees added after the phase 1 reviews: enum-constrained status columns, Python-side
updated_at (no implicit refresh under asyncpg), erasure cascades, embedding-dim guard."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import HandoffTicket
from app.appointments.models import Appointment, AppointmentStatus, PendingAction
from app.memory.models import PatientPreferenceHistory
from app.patients.models import Patient, PatientRelation
from app.waitlist.models import WaitlistEntry

if TYPE_CHECKING:
    from tests.conftest import RowFactory


# ------------------------------------------------------------------ status columns are enums


async def test_lowercase_status_is_rejected_before_reaching_the_database(
    factory: RowFactory,
) -> None:
    doctor = await factory.doctor()
    with pytest.raises(StatementError, match="confirmed"):
        await factory.appointment(doctor=doctor, status="confirmed")  # type: ignore[arg-type]


async def test_database_check_constraint_rejects_unknown_status_on_raw_insert(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    doctor = await factory.doctor()
    patient = await factory.patient()
    with pytest.raises(IntegrityError, match="appointment_status"):
        await db_session.execute(
            text(
                "INSERT INTO appointments (id, patient_id, booked_by, doctor_id, hospital_id, "
                "slot_start, slot_end, status) VALUES (gen_random_uuid(), :p, :p, :d, :h, "
                "now(), now() + interval '30 minutes', 'confirmed')"
            ),
            {"p": patient.id, "d": doctor.id, "h": doctor.hospital_id},
        )


async def test_lowercase_status_cannot_bypass_the_active_slot_index(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    """The bypass the code review reproduced: a casing typo slipped past uq_active_slot."""
    doctor = await factory.doctor()
    first = await factory.appointment(doctor=doctor, status=AppointmentStatus.CONFIRMED)
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                "INSERT INTO appointments (id, patient_id, booked_by, doctor_id, hospital_id, "
                "slot_start, slot_end, status) VALUES (gen_random_uuid(), :p, :p, :d, :h, "
                ":start, :end, 'confirmed')"
            ),
            {
                "p": first.patient_id,
                "d": doctor.id,
                "h": doctor.hospital_id,
                "start": first.slot_start,
                "end": first.slot_end,
            },
        )


async def test_status_round_trips_as_enum_member(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    appt = await factory.appointment(doctor=await factory.doctor(), status=AppointmentStatus.HELD)
    db_session.expunge_all()
    loaded = await db_session.scalar(select(Appointment).where(Appointment.id == appt.id))
    assert loaded is not None
    assert loaded.status is AppointmentStatus.HELD


# ------------------------------------------------------------------ updated_at under asyncpg


async def test_updated_at_is_readable_after_update_without_refresh(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    """Server-only onupdate expired the attribute and the next read raised MissingGreenlet."""
    appt = await factory.appointment(doctor=await factory.doctor(), status=AppointmentStatus.HELD)
    created = appt.updated_at
    assert created.tzinfo is not None
    appt.status = AppointmentStatus.CONFIRMED
    await db_session.flush()
    assert appt.updated_at >= created  # plain attribute read: must not touch the DB
    assert appt.updated_at.tzinfo is not None


async def test_updated_at_server_default_exists_for_raw_sql(db_session: AsyncSession) -> None:
    default = await db_session.scalar(
        text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'appointments' AND column_name = 'updated_at'"
        )
    )
    assert default == "now()"


# ------------------------------------------------------------------ erasure cascades


async def test_deleting_patient_cascades_to_relations_pending_actions_waitlist_history_tickets(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    guardian = await factory.patient()
    dependant = await factory.patient(phone=None)
    doctor = await factory.doctor()
    db_session.add_all(
        [
            PatientRelation(guardian_id=guardian.id, dependant_id=dependant.id, relation="mother"),
            PendingAction(patient_id=guardian.id, tool_name="book_appointment", args={}),
            WaitlistEntry(patient_id=guardian.id, doctor_id=doctor.id),
            PatientPreferenceHistory(patient_id=guardian.id, old_value=None, new_value={"x": 1}),
            HandoffTicket(patient_id=guardian.id, hospital_id=doctor.hospital_id, reason="test"),
        ]
    )
    await db_session.flush()

    await db_session.execute(text("DELETE FROM patients WHERE id = :id"), {"id": guardian.id})
    await db_session.flush()
    db_session.expunge_all()

    for model in (PatientRelation, PendingAction, WaitlistEntry, HandoffTicket):
        assert (await db_session.execute(select(model))).all() == [], model.__tablename__
    assert (await db_session.execute(select(PatientPreferenceHistory))).all() == []
    # the dependant row itself survives: only the link was removed
    assert await db_session.scalar(select(Patient).where(Patient.id == dependant.id)) is not None


async def test_status_server_defaults_apply_on_raw_insert(
    factory: RowFactory, db_session: AsyncSession
) -> None:
    patient = await factory.patient()
    await db_session.execute(
        text("INSERT INTO pending_actions (id, patient_id) VALUES (gen_random_uuid(), :p)"),
        {"p": patient.id},
    )
    status = await db_session.scalar(text("SELECT status FROM pending_actions"))
    assert status == "PENDING"


# ------------------------------------------------------------------ embedding dim guard


async def test_app_refuses_to_start_when_embedding_dim_mismatches_schema(
    app_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from app.config import get_settings
    from app.main import create_app

    monkeypatch.setenv("EMBEDDING_DIM", "768")
    get_settings.cache_clear()
    app = create_app()
    with pytest.raises(RuntimeError, match="EMBEDDING_DIM=768"):
        async with httpx.ASGITransport(app=app), app.router.lifespan_context(app):
            pass


def test_timestamps_helper_is_aware() -> None:
    from app.db import utcnow

    now = utcnow()
    assert now.tzinfo is UTC
    assert abs((now - datetime.now(UTC)).total_seconds()) < 1
