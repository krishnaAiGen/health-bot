from __future__ import annotations

import itertools
from datetime import UTC, date, time, timedelta
from zoneinfo import ZoneInfo

from app.seed import (
    EVENING,
    HOSPITALS,
    MORNING,
    PATIENTS,
    SLOT_MINUTES,
    DoctorSpec,
    generate_slot_starts,
)

IST = ZoneInfo("Asia/Kolkata")


def _spec(sessions: tuple[tuple[time, time], ...]) -> DoctorSpec:
    return DoctorSpec("X", "Dr X", "cardiology", "Main", "female", ("en",), sessions)


def test_slots_are_utc_and_within_local_hours() -> None:
    starts = generate_slot_starts(_spec(((time(9, 0), time(10, 0)),)), IST, date(2026, 12, 1), 1)
    assert [s.tzinfo for s in starts] == [UTC, UTC]
    local = [s.astimezone(IST) for s in starts]
    assert [t.time() for t in local] == [time(9, 0), time(9, 30)]


def test_sunday_is_closed_and_14_days_covered() -> None:
    # 2026-11-30 is a Monday; 14 days include two Sundays (Dec 6, Dec 13).
    starts = generate_slot_starts(_spec(((time(9, 0), time(9, 30)),)), IST, date(2026, 11, 30), 14)
    days = {s.astimezone(IST).date() for s in starts}
    assert len(days) == 12
    assert all(d.weekday() != 6 for d in days)


def test_demo_data_shape_matches_prd() -> None:
    assert len(HOSPITALS) == 2
    assert sum(len(h.doctors) for h in HOSPITALS) == 10
    assert len(PATIENTS) == 3
    ext_ids = [d.external_id for h in HOSPITALS for d in h.doctors]
    assert len(set(ext_ids)) == len(ext_ids)
    assert any(
        "Sharma" in d.name and d.specialty == "cardiology" for h in HOSPITALS for d in h.doctors
    )


def test_slot_that_would_overrun_the_session_end_is_dropped() -> None:
    starts = generate_slot_starts(_spec(((time(9, 0), time(9, 45)),)), IST, date(2026, 12, 1), 1)
    assert [s.astimezone(IST).time() for s in starts] == [time(9, 0)]


def test_full_day_with_both_sessions_yields_14_slots() -> None:
    # 09:00-13:00 = 8 slots, 17:00-20:00 = 6 slots
    starts = generate_slot_starts(_spec((MORNING, EVENING)), IST, date(2026, 12, 1), 1)
    assert len(starts) == 14


def test_slots_within_a_session_are_30_minutes_apart_and_increasing() -> None:
    starts = generate_slot_starts(_spec((MORNING,)), IST, date(2026, 12, 1), 1)
    gaps = {b - a for a, b in itertools.pairwise(starts)}
    assert gaps == {timedelta(minutes=SLOT_MINUTES)}
    assert starts == sorted(starts)


def test_no_slot_starts_inside_the_lunch_gap_or_after_closing() -> None:
    starts = generate_slot_starts(_spec((MORNING, EVENING)), IST, date(2026, 12, 1), 1)
    for local in (s.astimezone(IST).time() for s in starts):
        assert time(9, 0) <= local < time(13, 0) or time(17, 0) <= local < time(20, 0), local


def test_evening_only_doctor_has_no_morning_slots() -> None:
    evening_only = next(d for h in HOSPITALS for d in h.doctors if d.sessions == (EVENING,))
    starts = generate_slot_starts(evening_only, IST, date(2026, 12, 1), 1)
    assert starts and all(s.astimezone(IST).hour >= 17 for s in starts)


def test_zero_days_yields_no_slots() -> None:
    assert generate_slot_starts(_spec((MORNING,)), IST, date(2026, 12, 1), 0) == []


def test_a_single_sunday_yields_no_slots() -> None:
    assert generate_slot_starts(_spec((MORNING,)), IST, date(2026, 12, 6), 1) == []  # Sunday


def test_local_hours_are_kept_across_a_dst_change() -> None:
    """A hospital in a DST zone still opens at 09:00 local on both sides of the switch."""
    london = ZoneInfo("Europe/London")
    # 2026-03-29 is the UK spring-forward Sunday; Sat 28 (GMT) and Mon 30 (BST) are open.
    starts = generate_slot_starts(_spec(((time(9, 0), time(9, 30)),)), london, date(2026, 3, 28), 3)
    local = [s.astimezone(london) for s in starts]
    assert [t.date() for t in local] == [date(2026, 3, 28), date(2026, 3, 30)]
    assert all(t.time() == time(9, 0) for t in local)
    assert [s.hour for s in starts] == [9, 8]  # UTC shifts by one hour after DST starts


def test_slot_generation_never_returns_naive_datetimes() -> None:
    starts = generate_slot_starts(_spec((MORNING, EVENING)), IST, date(2026, 11, 30), 14)
    assert all(s.tzinfo is UTC for s in starts)


def test_all_hospital_timezones_are_valid_iana_names() -> None:
    for hospital in HOSPITALS:
        ZoneInfo(hospital.timezone)  # raises ZoneInfoNotFoundError if invalid


def test_demo_patient_phones_are_unique_e164() -> None:
    phones = [p.phone for p in PATIENTS]
    assert len(set(phones)) == len(phones)
    assert all(p.startswith("+") and p[1:].isdigit() and 10 <= len(p) <= 16 for p in phones)


def test_demo_channels_are_unique_and_one_per_hospital() -> None:
    channels = [h.channel_id for h in HOSPITALS]
    assert len(set(channels)) == len(HOSPITALS)


def test_demo_emergency_numbers_are_the_national_emergency_line() -> None:
    # docs/decisions.md: fictional landlines must not be shown to a real user
    assert all(h.emergency_number == "112" for h in HOSPITALS)


def test_demo_doctors_cover_cardiology_in_both_hospitals() -> None:
    # the PRD acceptance scenarios book cardiologists; both demo hospitals must offer one
    for hospital in HOSPITALS:
        assert any(d.specialty == "cardiology" for d in hospital.doctors), hospital.name
