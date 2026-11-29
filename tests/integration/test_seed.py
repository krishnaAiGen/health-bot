from __future__ import annotations

import importlib.util
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import get_settings
from app.hospitals.models import Channel, Doctor, Hospital, MockSlot
from app.patients.models import Patient
from app.seed import HOSPITALS, PATIENTS, seed_demo_data


async def test_seed_creates_prd_demo_data(db_session: AsyncSession) -> None:
    summary = await seed_demo_data(db_session, today=date(2026, 11, 30))
    assert not summary.skipped
    assert (summary.hospitals, summary.doctors, summary.patients) == (2, 10, 3)
    assert await db_session.scalar(select(func.count()).select_from(Hospital)) == 2
    assert await db_session.scalar(select(func.count()).select_from(Doctor)) == 10
    assert await db_session.scalar(select(func.count()).select_from(Patient)) == 3
    assert await db_session.scalar(select(func.count()).select_from(MockSlot)) == summary.slots
    assert summary.slots > 0
    # 14 calendar days of slots per doctor
    span = await db_session.execute(
        select(func.min(MockSlot.slot_start), func.max(MockSlot.slot_start))
    )
    first, last = span.one()
    assert (last.date() - first.date()).days <= 13


async def test_seed_is_idempotent(db_session: AsyncSession) -> None:
    first = await seed_demo_data(db_session, today=date(2026, 11, 30))
    second = await seed_demo_data(db_session, today=date(2026, 11, 30))
    assert not first.skipped and second.skipped
    assert await db_session.scalar(select(func.count()).select_from(Doctor)) == 10


# --------------------------------------------------------------------------- slot properties
# All checks convert slot_start into the owning hospital's timezone in SQL, the same way
# display code will (PRD 8: store UTC, convert with hospitals.timezone).

SEED_DAY = date(2026, 11, 30)  # a Monday; the 14-day window contains two Sundays

LOCAL_SLOTS = text(
    "SELECT s.doctor_external_id AS doctor, "
    "       (s.slot_start AT TIME ZONE h.timezone) AS local_start, "
    "       s.slot_end - s.slot_start AS duration "
    "FROM mock_slots s JOIN hospitals h ON h.id = s.hospital_id"
)


async def _seeded_local_slots(db_session: AsyncSession) -> list[tuple[str, datetime, timedelta]]:
    await seed_demo_data(db_session, today=SEED_DAY)
    rows = await db_session.execute(LOCAL_SLOTS)
    return [(str(r.doctor), r.local_start, r.duration) for r in rows]


async def test_seeded_slots_are_exactly_30_minutes(db_session: AsyncSession) -> None:
    rows = await _seeded_local_slots(db_session)
    assert rows
    assert {duration for _, _, duration in rows} == {timedelta(minutes=30)}


async def test_seeded_slot_start_precedes_slot_end(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    inverted = await db_session.scalar(
        select(func.count()).select_from(MockSlot).where(MockSlot.slot_start >= MockSlot.slot_end)
    )
    assert inverted == 0


async def test_seeded_slots_never_fall_on_a_sunday_in_hospital_time(
    db_session: AsyncSession,
) -> None:
    rows = await _seeded_local_slots(db_session)
    sundays = [local for _, local, _ in rows if local.weekday() == 6]
    assert sundays == []


async def test_each_seeded_doctor_has_slots_on_12_of_the_14_days(db_session: AsyncSession) -> None:
    rows = await _seeded_local_slots(db_session)
    days_per_doctor: dict[str, set[date]] = {}
    for doctor, local, _ in rows:
        days_per_doctor.setdefault(doctor, set()).add(local.date())
    assert len(days_per_doctor) == 10
    assert {len(days) for days in days_per_doctor.values()} == {12}


async def test_seeded_slots_cover_exactly_the_14_day_window_from_the_seed_day(
    db_session: AsyncSession,
) -> None:
    rows = await _seeded_local_slots(db_session)
    local_dates = {local.date() for _, local, _ in rows}
    window = [SEED_DAY + timedelta(days=i) for i in range(14)]
    open_days = [d for d in window if d.weekday() != 6]
    assert min(local_dates) == open_days[0] == SEED_DAY
    assert max(local_dates) == open_days[-1]  # day 14 (2026-12-13) is a Sunday
    assert local_dates == set(open_days)


async def test_seeded_slots_fall_within_clinic_hours_in_hospital_time(
    db_session: AsyncSession,
) -> None:
    rows = await _seeded_local_slots(db_session)

    def in_clinic_hours(t: time) -> bool:
        return time(9, 0) <= t < time(13, 0) or time(17, 0) <= t < time(20, 0)

    outside = [local for _, local, _ in rows if not in_clinic_hours(local.time())]
    assert outside == []


async def test_seeded_slot_count_matches_sessions_per_doctor(db_session: AsyncSession) -> None:
    """12 open days x (8 morning + 6 evening) slots, fewer for single-session doctors."""
    rows = await _seeded_local_slots(db_session)
    per_doctor: dict[str, int] = {}
    for doctor, _, _ in rows:
        per_doctor[doctor] = per_doctor.get(doctor, 0) + 1
    expected = {
        d.external_id: 12
        * sum(((e.hour * 60 + e.minute) - (s.hour * 60 + s.minute)) // 30 for s, e in d.sessions)
        for h in HOSPITALS
        for d in h.doctors
    }
    assert per_doctor == expected
    assert sum(expected.values()) == 12 * (8 * 14 + 6 + 8)


async def test_seeded_slots_are_unbooked(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    booked = await db_session.scalar(
        select(func.count()).select_from(MockSlot).where(MockSlot.booked_ref.is_not(None))
    )
    assert booked == 0


async def test_seeded_slots_belong_to_seeded_doctors(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    orphans = await db_session.scalar(
        text(
            "SELECT count(*) FROM mock_slots s LEFT JOIN doctors d "
            "ON d.hospital_id = s.hospital_id AND d.external_id = s.doctor_external_id "
            "WHERE d.id IS NULL"
        )
    )
    assert orphans == 0


async def test_seeded_slots_are_unique_per_doctor_and_start(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    duplicates = await db_session.scalar(
        text(
            "SELECT count(*) FROM (SELECT 1 FROM mock_slots "
            "GROUP BY hospital_id, doctor_external_id, slot_start HAVING count(*) > 1) d"
        )
    )
    assert duplicates == 0


# --------------------------------------------------------------------------- other seeded rows


async def test_seeded_patients_have_not_yet_been_asked_for_consent(
    db_session: AsyncSession,
) -> None:
    """Acceptance scenario 1 starts with the consent prompt, so demo patients must be unasked."""
    await seed_demo_data(db_session, today=SEED_DAY)
    asked = await db_session.scalar(
        select(func.count()).select_from(Patient).where(Patient.memory_consent.is_not(None))
    )
    assert asked == 0


async def test_seeded_patients_have_phone_dob_and_language(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    rows = (await db_session.scalars(select(Patient))).all()
    assert {p.phone for p in rows} == {spec.phone for spec in PATIENTS}
    assert all(p.dob is not None and p.preferred_language in ("en", "hi") for p in rows)


async def test_each_seeded_hospital_has_one_channel_and_mock_adapter(
    db_session: AsyncSession,
) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    hospitals = (await db_session.scalars(select(Hospital))).all()
    channels = (await db_session.scalars(select(Channel))).all()
    assert all(h.adapter_type == "mock" and h.adapter_config is None for h in hospitals)
    assert sorted(c.hospital_id for c in channels) == sorted(h.id for h in hospitals)


async def test_seeded_doctors_are_active_with_languages(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    doctors = (await db_session.scalars(select(Doctor))).all()
    assert all(d.active and d.languages and "en" in d.languages for d in doctors)


async def test_seed_commits_so_data_is_visible_to_other_connections(
    db_session: AsyncSession, docker_services: dict[str, str]
) -> None:
    await seed_demo_data(db_session, today=SEED_DAY)
    other = create_async_engine(docker_services["db_url"])
    try:
        async with other.connect() as conn:
            n = await conn.scalar(text("SELECT count(*) FROM hospitals"))
    finally:
        await other.dispose()
    assert n == 2


# --------------------------------------------------------------------------- scripts/seed.py


def _load_seed_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "seed.py"
    spec = importlib.util.spec_from_file_location("seed_script", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_seed_script_seeds_and_prints_summary(
    app_runtime: None, db_session: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load_seed_script()
    code = await script.main(force=False)
    out = capsys.readouterr().out
    assert code == 0
    assert out.startswith("Seeded 2 hospitals, 10 doctors,") and "3 patients" in out
    assert await db_session.scalar(select(func.count()).select_from(Hospital)) == 2


async def test_seed_script_reports_skip_on_rerun(
    app_runtime: None, db_session: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load_seed_script()
    assert await script.main(force=False) == 0
    assert await script.main(force=False) == 0
    assert "Seed skipped" in capsys.readouterr().out
    assert await db_session.scalar(select(func.count()).select_from(Doctor)) == 10


@pytest.mark.parametrize("env", ["staging", "prod"])
async def test_seed_script_refuses_to_run_in_deployed_env_without_force(
    app_runtime: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: str,
) -> None:
    monkeypatch.setenv("ENV", env)
    monkeypatch.setenv("JWT_SECRET", "a-real-secret")
    monkeypatch.setenv("ENCRYPTION_KEY", "a-real-key")
    get_settings.cache_clear()
    script = _load_seed_script()
    code = await script.main(force=False)
    assert code == 2
    assert "Refusing" in capsys.readouterr().out
    assert await db_session.scalar(select(func.count()).select_from(Hospital)) == 0


async def test_seed_script_force_flag_overrides_deployed_env_guard(
    app_runtime: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("JWT_SECRET", "a-real-secret")
    monkeypatch.setenv("ENCRYPTION_KEY", "a-real-key")
    get_settings.cache_clear()
    script = _load_seed_script()
    assert await script.main(force=True) == 0
    assert await db_session.scalar(select(func.count()).select_from(Hospital)) == 2
