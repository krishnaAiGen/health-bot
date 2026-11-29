"""score_slot / score_doctor (PRD 6.4): deterministic ranking from the profile."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.appointments.ranking import PrefEntry, Profile, score_doctor, score_slot

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 08:30 IST
DOC_A = uuid.uuid4()
DOC_B = uuid.uuid4()


@dataclass(frozen=True)
class S:
    doctor_id: uuid.UUID
    start: datetime
    branch: str | None = "Bandra"
    doctor_gender: str | None = "male"
    doctor_languages: tuple[str, ...] = ("en",)
    specialty: str | None = "cardiology"
    timezone: str = "Asia/Kolkata"


def ist(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=UTC) - timedelta(hours=5, minutes=30)


def test_empty_profile_prefers_sooner_slot() -> None:
    soon, later = S(DOC_A, ist(2, 9)), S(DOC_A, ist(5, 9))
    p = Profile.empty()
    assert score_slot(soon, p, NOW) > score_slot(later, p, NOW)


def test_preferred_doctor_outweighs_a_few_days() -> None:
    p = Profile([PrefEntry("preferred_doctor", {"doctor_id": str(DOC_B)}, 1.0)])
    other_soon, preferred_later = S(DOC_A, ist(2, 9)), S(DOC_B, ist(6, 9))
    assert score_slot(preferred_later, p, NOW) > score_slot(other_soon, p, NOW)


def test_avoided_doctor_sinks_below_everyone() -> None:
    p = Profile([PrefEntry("avoided_doctor", {"doctor_id": str(DOC_A)}, 0.3)])
    assert score_slot(S(DOC_A, ist(2, 9)), p, NOW) < score_slot(S(DOC_B, ist(10, 9)), p, NOW)


def test_time_window_uses_hospital_local_time() -> None:
    p = Profile([PrefEntry("preferred_time_window", {"start": "17:00", "end": "20:00"}, 0.7)])
    morning, evening = S(DOC_A, ist(2, 9)), S(DOC_A, ist(2, 17, 30))
    assert score_slot(evening, p, NOW) > score_slot(morning, p, NOW)


def test_scoped_preference_applies_only_to_its_specialty() -> None:
    p = Profile(
        [PrefEntry("preferred_doctor", {"doctor_id": str(DOC_B)}, 1.0, {"specialty": "cardiology"})]
    )
    assert p.w("preferred_doctor", str(DOC_B), specialty="cardiology") == 1.0
    assert p.w("preferred_doctor", str(DOC_B), specialty="orthopedics") == 0.0
    assert p.w("preferred_doctor", str(DOC_B), specialty=None) == 0.0


def test_entries_below_min_confidence_are_ignored() -> None:
    p = Profile([PrefEntry("preferred_doctor", str(DOC_B), 0.29)])
    assert not p
    assert p.w("preferred_doctor", str(DOC_B)) == 0.0


def test_weight_is_match_times_confidence() -> None:
    p = Profile([PrefEntry("doctor_language", "hi", 0.6)])
    assert p.w("doctor_language", ["en", "hi"]) == 0.6
    assert p.w("doctor_language", ["en"]) == 0.0


def test_branch_matches_case_insensitively_from_dict_value() -> None:
    p = Profile([PrefEntry("preferred_branch", {"hospital_id": "h", "branch": "bandra"}, 0.7)])
    assert p.w("preferred_branch", "Bandra") == 0.7


@dataclass(frozen=True)
class D:
    id: uuid.UUID
    hospital_id: uuid.UUID
    branch: str | None
    gender: str | None
    languages: tuple[str, ...]
    specialty: str | None


def test_score_doctor_puts_scoped_preferred_doctor_first() -> None:
    h = uuid.uuid4()
    a = D(DOC_A, h, "Andheri", "female", ("en",), "cardiology")
    b = D(DOC_B, h, "Bandra", "male", ("en", "hi"), "cardiology")
    p = Profile(
        [PrefEntry("preferred_doctor", {"doctor_id": str(DOC_B)}, 1.0, {"specialty": "cardiology"})]
    )
    ranked = sorted([a, b], key=lambda d: -score_doctor(d, p))
    assert ranked[0] is b
