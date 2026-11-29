"""Schema guarantees that phase 2+ business logic relies on (PRD 8.1).

Each test exercises one constraint against the real migrated Postgres: the database, not the
ORM, is what has to reject the bad row."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.models import AppointmentStatus
from app.channel.models import MessageLog
from app.events.models import ProcessedEvent
from app.hospitals.models import Doctor, MockSlot
from app.memory.models import MemoryNote, PatientPreference, PreferenceSource
from app.patients.models import Patient, PatientRelation
from app.scheduler.models import ScheduledJob

if TYPE_CHECKING:
    from tests.conftest import RowFactory

SLOT_START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ACTIVE = (AppointmentStatus.HELD, AppointmentStatus.CONFIRMED)
INACTIVE = (
    AppointmentStatus.CANCELLED,
    AppointmentStatus.RESCHEDULED,
    AppointmentStatus.COMPLETED,
    AppointmentStatus.NO_SHOW,
)


# --------------------------------------------------------------------------- uq_active_slot


@pytest.mark.parametrize("first", ACTIVE)
@pytest.mark.parametrize("second", ACTIVE)
async def test_active_slot_index_rejects_second_active_row_for_same_doctor_and_start(
    factory: RowFactory, first: AppointmentStatus, second: AppointmentStatus
) -> None:
    doctor = await factory.doctor()
    await factory.appointment(doctor=doctor, status=first)
    with pytest.raises(IntegrityError, match="uq_active_slot"):
        await factory.appointment(doctor=doctor, status=second)


@pytest.mark.parametrize("inactive", INACTIVE)
async def test_active_slot_index_allows_new_booking_when_existing_row_is_inactive(
    factory: RowFactory, inactive: AppointmentStatus
) -> None:
    doctor = await factory.doctor()
    await factory.appointment(doctor=doctor, status=inactive)
    rebooked = await factory.appointment(doctor=doctor, status=AppointmentStatus.CONFIRMED)
    assert rebooked.id is not None


async def test_cancelling_a_confirmed_booking_frees_the_slot_for_rebooking(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    doctor = await factory.doctor()
    first = await factory.appointment(doctor=doctor, status=AppointmentStatus.CONFIRMED)
    first.status = AppointmentStatus.CANCELLED
    await db_session.flush()
    second = await factory.appointment(doctor=doctor, status=AppointmentStatus.CONFIRMED)
    assert second.id != first.id


async def test_active_slot_index_allows_same_start_for_different_doctors(
    factory: RowFactory,
) -> None:
    hospital = await factory.hospital()
    d1 = await factory.doctor(hospital)
    d2 = await factory.doctor(hospital)
    await factory.appointment(doctor=d1)
    other = await factory.appointment(doctor=d2)
    assert other.slot_start == SLOT_START


async def test_active_slot_index_allows_same_doctor_at_different_start(
    factory: RowFactory,
) -> None:
    doctor = await factory.doctor()
    await factory.appointment(doctor=doctor, slot_start=SLOT_START)
    later = await factory.appointment(doctor=doctor, slot_start=SLOT_START + timedelta(minutes=30))
    assert later.id is not None


async def test_active_slot_index_treats_same_instant_in_other_timezone_as_a_clash(
    factory: RowFactory,
) -> None:
    """09:00 UTC and 14:30 IST are one slot; a different tz offset must not bypass the guard."""
    from zoneinfo import ZoneInfo

    doctor = await factory.doctor()
    await factory.appointment(doctor=doctor, slot_start=SLOT_START)
    same_instant_ist = SLOT_START.astimezone(ZoneInfo("Asia/Kolkata"))
    with pytest.raises(IntegrityError, match="uq_active_slot"):
        await factory.appointment(doctor=doctor, slot_start=same_instant_ist)


# --------------------------------------------------------------------------- appointments.action_id


async def test_appointment_action_id_is_unique(factory: RowFactory) -> None:
    doctor = await factory.doctor()
    action_id = uuid.uuid4()
    await factory.appointment(doctor=doctor, action_id=action_id)
    with pytest.raises(IntegrityError, match="action_id"):
        await factory.appointment(
            doctor=doctor, slot_start=SLOT_START + timedelta(hours=1), action_id=action_id
        )


async def test_appointment_action_id_may_be_null_on_many_rows(factory: RowFactory) -> None:
    doctor = await factory.doctor()
    await factory.appointment(doctor=doctor, action_id=None)
    second = await factory.appointment(
        doctor=doctor, slot_start=SLOT_START + timedelta(hours=1), action_id=None
    )
    assert second.action_id is None


# --------------------------------------------------------------------------- patients


async def test_patient_phone_is_unique(factory: RowFactory) -> None:
    await factory.patient(phone="+919800000099")
    with pytest.raises(IntegrityError, match="phone"):
        await factory.patient(phone="+919800000099")


async def test_dependants_without_phone_do_not_collide(factory: RowFactory) -> None:
    mother = await factory.patient(phone=None, name="Mother")
    father = await factory.patient(phone=None, name="Father")
    assert mother.id != father.id


async def test_patient_relation_rejects_duplicate_guardian_dependant_pair(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    guardian = await factory.patient()
    dependant = await factory.patient(phone=None)
    db_session.add(
        PatientRelation(guardian_id=guardian.id, dependant_id=dependant.id, relation="mother")
    )
    await db_session.flush()
    db_session.add(
        PatientRelation(guardian_id=guardian.id, dependant_id=dependant.id, relation="parent")
    )
    with pytest.raises(IntegrityError, match="patient_relations_pkey"):
        await db_session.flush()


# --------------------------------------------------------------------------- scheduled_jobs


async def test_scheduled_job_dedupe_key_is_unique(db_session: AsyncSession) -> None:
    run_at = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    db_session.add(ScheduledJob(type="reminder", run_at=run_at, dedupe_key="reminder:appt-1:24h"))
    await db_session.flush()
    db_session.add(ScheduledJob(type="reminder", run_at=run_at, dedupe_key="reminder:appt-1:24h"))
    with pytest.raises(IntegrityError, match="dedupe_key"):
        await db_session.flush()


async def test_scheduled_jobs_without_dedupe_key_do_not_collide(db_session: AsyncSession) -> None:
    db_session.add(ScheduledJob(type="follow_up", dedupe_key=None))
    db_session.add(ScheduledJob(type="follow_up", dedupe_key=None))
    await db_session.flush()
    assert await db_session.scalar(select(func.count()).select_from(ScheduledJob)) == 2


# --------------------------------------------------------------------------- patient_preferences


def _pref(
    patient: Patient,
    *,
    key: str = "preferred_doctor",
    scope: dict[str, object] | None = None,
    value: object = "d_42",
) -> PatientPreference:
    return PatientPreference(
        patient_id=patient.id,
        category="doctor",
        key=key,
        value=value,
        scope=scope if scope is not None else {},
        source=PreferenceSource.EXPLICIT,
        confidence=1.0,
    )


async def test_patient_preference_unique_per_patient_category_key_and_scope(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    db_session.add(_pref(patient, scope={"specialty": "cardiology"}))
    await db_session.flush()
    db_session.add(_pref(patient, scope={"specialty": "cardiology"}, value="d_43"))
    with pytest.raises(IntegrityError, match="uq_patient_preference"):
        await db_session.flush()


async def test_patient_preference_same_key_allowed_with_different_scope(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    db_session.add(_pref(patient, scope={"specialty": "cardiology"}))
    db_session.add(_pref(patient, scope={"specialty": "orthopedics"}))
    db_session.add(_pref(patient, scope={}))
    await db_session.flush()
    n = await db_session.scalar(select(func.count()).select_from(PatientPreference))
    assert n == 3


async def test_patient_preference_same_key_allowed_for_different_patients(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    a = await factory.patient()
    b = await factory.patient()
    db_session.add(_pref(a))
    db_session.add(_pref(b))
    await db_session.flush()
    n = await db_session.scalar(select(func.count()).select_from(PatientPreference))
    assert n == 2


async def test_deleting_patient_cascades_to_preferences(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    db_session.add(_pref(patient))
    await db_session.flush()
    await db_session.execute(delete(Patient).where(Patient.id == patient.id))
    remaining = await db_session.scalar(
        select(func.count())
        .select_from(PatientPreference)
        .where(PatientPreference.patient_id == patient.id)
    )
    assert remaining == 0


async def test_deleting_patient_cascades_to_memory_notes(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    patient = await factory.patient()
    db_session.add(MemoryNote(patient_id=patient.id, text="uses a wheelchair", confidence=0.9))
    await db_session.flush()
    await db_session.execute(delete(Patient).where(Patient.id == patient.id))
    remaining = await db_session.scalar(
        select(func.count()).select_from(MemoryNote).where(MemoryNote.patient_id == patient.id)
    )
    assert remaining == 0


async def test_deleting_patient_does_not_touch_other_patients_memory(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    gone = await factory.patient()
    kept = await factory.patient()
    db_session.add(_pref(gone))
    db_session.add(_pref(kept))
    db_session.add(MemoryNote(patient_id=kept.id, text="prefers mornings"))
    await db_session.flush()
    await db_session.execute(delete(Patient).where(Patient.id == gone.id))
    prefs = await db_session.scalar(select(func.count()).select_from(PatientPreference))
    notes = await db_session.scalar(select(func.count()).select_from(MemoryNote))
    assert (prefs, notes) == (1, 1)


# --------------------------------------------------------------------------- processed_events


async def test_processed_event_rejects_same_event_twice_for_one_consumer(
    db_session: AsyncSession,
) -> None:
    event_id = uuid.uuid4()
    db_session.add(ProcessedEvent(event_id=event_id, consumer="waitlist"))
    await db_session.flush()
    db_session.add(ProcessedEvent(event_id=event_id, consumer="waitlist"))
    with pytest.raises(IntegrityError, match="processed_events_pkey"):
        await db_session.flush()


async def test_processed_event_allows_same_event_for_different_consumers(
    db_session: AsyncSession,
) -> None:
    event_id = uuid.uuid4()
    db_session.add(ProcessedEvent(event_id=event_id, consumer="waitlist"))
    db_session.add(ProcessedEvent(event_id=event_id, consumer="notifications"))
    db_session.add(ProcessedEvent(event_id=event_id, consumer="memory-inference"))
    await db_session.flush()
    n = await db_session.scalar(
        select(func.count()).select_from(ProcessedEvent).where(ProcessedEvent.event_id == event_id)
    )
    assert n == 3


# --------------------------------------------------------------------------- message_log


async def test_message_log_wa_message_id_is_unique(db_session: AsyncSession) -> None:
    db_session.add(MessageLog(wa_message_id="wamid.ABC", direction="inbound", body={"t": "hi"}))
    await db_session.flush()
    db_session.add(MessageLog(wa_message_id="wamid.ABC", direction="inbound", body={"t": "hi"}))
    with pytest.raises(IntegrityError, match="wa_message_id"):
        await db_session.flush()


async def test_message_log_outbound_rows_without_wa_id_do_not_collide(
    db_session: AsyncSession,
) -> None:
    db_session.add(MessageLog(wa_message_id=None, direction="outbound"))
    db_session.add(MessageLog(wa_message_id=None, direction="outbound"))
    await db_session.flush()
    assert await db_session.scalar(select(func.count()).select_from(MessageLog)) == 2


# --------------------------------------------------------------------------- doctors / mock_slots


async def test_doctor_external_id_is_unique_within_a_hospital(factory: RowFactory) -> None:
    hospital = await factory.hospital()
    await factory.doctor(hospital, external_id="D-1")
    with pytest.raises(IntegrityError, match="uq_doctor_external"):
        await factory.doctor(hospital, external_id="D-1")


async def test_doctor_external_id_may_repeat_across_hospitals(factory: RowFactory) -> None:
    h1 = await factory.hospital()
    h2 = await factory.hospital()
    a = await factory.doctor(h1, external_id="D-1")
    b = await factory.doctor(h2, external_id="D-1")
    assert a.id != b.id


async def test_mock_slot_is_unique_per_hospital_doctor_and_start(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    doctor = await factory.doctor()
    for _ in range(2):
        db_session.add(
            MockSlot(
                hospital_id=doctor.hospital_id,
                doctor_external_id=doctor.external_id,
                slot_start=SLOT_START,
                slot_end=SLOT_START + timedelta(minutes=30),
            )
        )
    with pytest.raises(IntegrityError, match="uq_mock_slot"):
        await db_session.flush()


async def test_appointment_requires_an_existing_doctor(factory: RowFactory) -> None:
    doctor = await factory.doctor()
    ghost = Doctor(id=uuid.uuid4(), hospital_id=doctor.hospital_id, external_id="ghost")
    with pytest.raises(IntegrityError, match="doctor_id"):
        await factory.appointment(doctor=ghost)


async def test_deleting_patient_with_appointments_is_blocked(
    db_session: AsyncSession, factory: RowFactory
) -> None:
    """Appointment history is hospital data; a patient delete must not silently remove it."""
    doctor = await factory.doctor()
    patient = await factory.patient()
    await factory.appointment(doctor=doctor, patient=patient)
    with pytest.raises(IntegrityError, match="appointments"):
        await db_session.execute(delete(Patient).where(Patient.id == patient.id))
