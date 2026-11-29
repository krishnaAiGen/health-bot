from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import get_settings
from app.hospitals.models import Channel, Doctor, Hospital, MockSlot
from app.patients.models import Patient
from app.seed import HOSPITALS, PATIENTS, seed_demo_data, top_up_mock_slots


async def test_seed_creates_prd_demo_data(db_session: AsyncSession) -> None:
    summary = await seed_demo_data(db_session, today=date(2026, 11, 30), now=SEED_NOW)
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
    first = await seed_demo_data(db_session, today=date(2026, 11, 30), now=SEED_NOW)
    second = await seed_demo_data(db_session, today=date(2026, 11, 30), now=SEED_NOW)
    assert not first.skipped and second.skipped
    assert await db_session.scalar(select(func.count()).select_from(Doctor)) == 10


# --------------------------------------------------------------------------- slot properties
# All checks convert slot_start into the owning hospital's timezone in SQL, the same way
# display code will (PRD 8: store UTC, convert with hospitals.timezone).

SEED_DAY = date(2026, 11, 30)  # a Monday; the 14-day window contains two Sundays
# Midnight IST on the seed day: before every slot, so "skip past slots" removes nothing.
SEED_NOW = datetime(2026, 11, 29, 18, 30, tzinfo=UTC)

LOCAL_SLOTS = text(
    "SELECT s.doctor_external_id AS doctor, "
    "       (s.slot_start AT TIME ZONE h.timezone) AS local_start, "
    "       s.slot_end - s.slot_start AS duration "
    "FROM mock_slots s JOIN hospitals h ON h.id = s.hospital_id"
)


async def _seeded_local_slots(db_session: AsyncSession) -> list[tuple[str, datetime, timedelta]]:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    rows = await db_session.execute(LOCAL_SLOTS)
    return [(str(r.doctor), r.local_start, r.duration) for r in rows]


async def test_seeded_slots_are_exactly_30_minutes(db_session: AsyncSession) -> None:
    rows = await _seeded_local_slots(db_session)
    assert rows
    assert {duration for _, _, duration in rows} == {timedelta(minutes=30)}


async def test_seeded_slot_start_precedes_slot_end(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    inverted = await db_session.scalar(
        select(func.count()).select_from(MockSlot).where(MockSlot.slot_start >= MockSlot.slot_end)
    )
    assert inverted == 0


async def test_demo_hospitals_are_open_every_day_including_sunday(
    db_session: AsyncSession,
) -> None:
    """Demo data is open 7 days a week so a demo always has availability from today."""
    rows = await _seeded_local_slots(db_session)
    assert any(local.weekday() == 6 for _, local, _ in rows)


async def test_each_seeded_doctor_has_slots_on_all_14_days(db_session: AsyncSession) -> None:
    rows = await _seeded_local_slots(db_session)
    days_per_doctor: dict[str, set[date]] = {}
    for doctor, local, _ in rows:
        days_per_doctor.setdefault(doctor, set()).add(local.date())
    assert len(days_per_doctor) == 10
    assert {len(days) for days in days_per_doctor.values()} == {14}


async def test_seeded_slots_cover_exactly_the_14_day_window_from_the_seed_day(
    db_session: AsyncSession,
) -> None:
    rows = await _seeded_local_slots(db_session)
    local_dates = {local.date() for _, local, _ in rows}
    assert local_dates == {SEED_DAY + timedelta(days=i) for i in range(14)}


async def test_seeded_slots_fall_within_clinic_hours_in_hospital_time(
    db_session: AsyncSession,
) -> None:
    rows = await _seeded_local_slots(db_session)

    def in_clinic_hours(t: time) -> bool:
        return time(9, 0) <= t < time(13, 0) or time(17, 0) <= t < time(20, 0)

    outside = [local for _, local, _ in rows if not in_clinic_hours(local.time())]
    assert outside == []


async def test_seeded_slot_count_matches_sessions_per_doctor(db_session: AsyncSession) -> None:
    """14 open days x (8 morning + 6 evening) slots, fewer for single-session doctors."""
    rows = await _seeded_local_slots(db_session)
    per_doctor: dict[str, int] = {}
    for doctor, _, _ in rows:
        per_doctor[doctor] = per_doctor.get(doctor, 0) + 1
    expected = {
        d.external_id: 14
        * sum(((e.hour * 60 + e.minute) - (s.hour * 60 + s.minute)) // 30 for s, e in d.sessions)
        for h in HOSPITALS
        for d in h.doctors
    }
    assert per_doctor == expected
    assert sum(expected.values()) == 14 * (9 * 14 + 6)  # one evening-only doctor


async def test_seeding_today_skips_slots_that_already_started(db_session: AsyncSession) -> None:
    """Seeded at 13:45 IST: today's morning is gone, the evening is bookable, and every doctor
    has at least 5 slots from today."""
    now = datetime(2026, 11, 29, 8, 15, tzinfo=UTC)  # 13:45 IST
    await seed_demo_data(db_session, today=date(2026, 11, 29), now=now)
    rows = (await db_session.execute(LOCAL_SLOTS)).all()
    assert all(r.local_start >= datetime(2026, 11, 29, 14, 0) for r in rows)
    today_evening = [r for r in rows if r.local_start.date() == date(2026, 11, 29)]
    assert today_evening and all(r.local_start.hour >= 17 for r in today_evening)
    per_doctor: dict[str, int] = {}
    for r in rows:
        per_doctor[str(r.doctor)] = per_doctor.get(str(r.doctor), 0) + 1
    assert len(per_doctor) == 10 and min(per_doctor.values()) >= 5
    today_per_doctor = {str(r.doctor) for r in today_evening}
    assert len(today_per_doctor) == 10  # every doctor is bookable later today


async def test_rerun_tops_up_slots_from_today_without_touching_existing(
    db_session: AsyncSession,
) -> None:
    first = await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    await db_session.execute(
        text(
            "UPDATE mock_slots SET booked_ref = 'MOCK-x' "
            "WHERE ctid = (SELECT min(ctid) FROM mock_slots)"
        )
    )
    await db_session.commit()
    later = SEED_DAY + timedelta(days=5)
    again = await seed_demo_data(
        db_session, today=later, now=datetime(2026, 12, 4, 18, 30, tzinfo=UTC)
    )
    assert again.skipped and again.slots == 5 * 132  # days 15-19 added for the 10 doctors
    total = await db_session.scalar(select(func.count()).select_from(MockSlot))
    assert total == first.slots + again.slots
    booked = await db_session.scalar(
        select(func.count()).select_from(MockSlot).where(MockSlot.booked_ref.is_not(None))
    )
    assert booked == 1  # an existing booking is kept
    assert (
        await top_up_mock_slots(
            db_session, today=later, now=datetime(2026, 12, 4, 18, 30, tzinfo=UTC)
        )
        == 0
    )


async def test_seeded_slots_are_unbooked(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    booked = await db_session.scalar(
        select(func.count()).select_from(MockSlot).where(MockSlot.booked_ref.is_not(None))
    )
    assert booked == 0


async def test_seeded_slots_belong_to_seeded_doctors(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    orphans = await db_session.scalar(
        text(
            "SELECT count(*) FROM mock_slots s LEFT JOIN doctors d "
            "ON d.hospital_id = s.hospital_id AND d.external_id = s.doctor_external_id "
            "WHERE d.id IS NULL"
        )
    )
    assert orphans == 0


async def test_seeded_slots_are_unique_per_doctor_and_start(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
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
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    asked = await db_session.scalar(
        select(func.count()).select_from(Patient).where(Patient.memory_consent.is_not(None))
    )
    assert asked == 0


async def test_seeded_patients_have_phone_dob_and_language(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    rows = (await db_session.scalars(select(Patient))).all()
    assert {p.phone for p in rows} == {spec.phone for spec in PATIENTS}
    assert all(p.dob is not None and p.preferred_language in ("en", "hi") for p in rows)


async def test_each_seeded_hospital_has_one_channel_and_mock_adapter(
    db_session: AsyncSession,
) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    hospitals = (await db_session.scalars(select(Hospital))).all()
    channels = (await db_session.scalars(select(Channel))).all()
    assert all(h.adapter_type == "mock" and h.adapter_config is None for h in hospitals)
    assert sorted(c.hospital_id for c in channels) == sorted(h.id for h in hospitals)


async def test_seeded_doctors_are_active_with_languages(db_session: AsyncSession) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
    doctors = (await db_session.scalars(select(Doctor))).all()
    assert all(d.active and d.languages and "en" in d.languages for d in doctors)


async def test_seed_commits_so_data_is_visible_to_other_connections(
    db_session: AsyncSession, docker_services: dict[str, str]
) -> None:
    await seed_demo_data(db_session, today=SEED_DAY, now=SEED_NOW)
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
    assert "Demo data already exists: added 0 mock slots" in capsys.readouterr().out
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
