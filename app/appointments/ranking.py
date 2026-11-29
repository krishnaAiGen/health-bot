"""Deterministic slot and doctor ranking from the personalization profile (PRD 6.4).

The LLM never ranks: tools call these functions and present results in order."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Protocol
from zoneinfo import ZoneInfo

# Reads ignore entries below this effective confidence (PRD 6.3).
MIN_RANKING_CONFIDENCE = 0.3


@dataclass(frozen=True)
class PrefEntry:
    key: str
    value: Any
    confidence: float
    scope: dict[str, Any] = field(default_factory=dict)


def _norm(v: Any) -> str:
    return str(v).strip().lower()


def _value_matches(key: str, value: Any, candidate: Any) -> bool:
    if candidate is None:
        return False
    if key in ("preferred_doctor", "avoided_doctor"):
        wanted = value.get("doctor_id") if isinstance(value, dict) else value
        return _norm(wanted) == _norm(candidate)
    if key == "preferred_branch":
        wanted = value.get("branch") if isinstance(value, dict) else value
        return _norm(wanted) == _norm(candidate)
    if key == "preferred_hospital":
        wanted = value.get("hospital_id") if isinstance(value, dict) else value
        return _norm(wanted) == _norm(candidate)
    if key == "doctor_language":
        langs = candidate if isinstance(candidate, list | tuple | set) else [candidate]
        return _norm(value) in {_norm(x) for x in langs}
    return _norm(value) == _norm(candidate)


def parse_hhmm(text: str) -> time:
    hh, mm = text.split(":")
    return time(int(hh), int(mm))


class Profile:
    """Profile entries with a lookup that respects scope ({"specialty": ...}) and confidence."""

    def __init__(
        self, entries: Iterable[PrefEntry], *, min_confidence: float = MIN_RANKING_CONFIDENCE
    ) -> None:
        self.entries = [e for e in entries if e.confidence >= min_confidence]

    @classmethod
    def empty(cls) -> Profile:
        return cls([])

    def __bool__(self) -> bool:
        return bool(self.entries)

    def _applicable(self, key: str, specialty: str | None) -> list[PrefEntry]:
        out = []
        for e in self.entries:
            if e.key != key:
                continue
            scoped = e.scope.get("specialty") if e.scope else None
            if scoped is None or (specialty is not None and _norm(scoped) == _norm(specialty)):
                out.append(e)
        return out

    def w(self, key: str, candidate: Any, *, specialty: str | None = None) -> float:
        """match(0/1) * confidence, the best matching entry wins."""
        return max(
            (
                e.confidence
                for e in self._applicable(key, specialty)
                if _value_matches(key, e.value, candidate)
            ),
            default=0.0,
        )

    def in_window(self, key: str, local: time, *, specialty: str | None = None) -> float:
        best = 0.0
        for e in self._applicable(key, specialty):
            v = e.value
            if not isinstance(v, dict) or "start" not in v or "end" not in v:
                continue
            try:
                lo, hi = parse_hhmm(str(v["start"])), parse_hhmm(str(v["end"]))
            except ValueError:
                continue
            if lo <= local < hi:
                best = max(best, e.confidence)
        return best

    def value(self, key: str, *, specialty: str | None = None) -> Any:
        entries = sorted(self._applicable(key, specialty), key=lambda e: -e.confidence)
        return entries[0].value if entries else None


class RankableSlot(Protocol):
    @property
    def doctor_id(self) -> uuid.UUID: ...
    @property
    def start(self) -> datetime: ...
    @property
    def branch(self) -> str | None: ...
    @property
    def doctor_gender(self) -> str | None: ...
    @property
    def doctor_languages(self) -> tuple[str, ...]: ...
    @property
    def specialty(self) -> str | None: ...
    @property
    def timezone(self) -> str: ...


def score_slot(slot: RankableSlot, p: Profile, now: datetime) -> float:
    spec = slot.specialty
    local = slot.start.astimezone(ZoneInfo(slot.timezone)).time()
    s = 5 * p.w("preferred_doctor", str(slot.doctor_id), specialty=spec)
    s -= 10 * p.w("avoided_doctor", str(slot.doctor_id), specialty=spec)
    s += 3 * p.w("preferred_branch", slot.branch, specialty=spec)
    s += 2 * p.in_window("preferred_time_window", local, specialty=spec)
    s += 1 * p.w("doctor_gender", slot.doctor_gender, specialty=spec)
    s += 1 * p.w("doctor_language", list(slot.doctor_languages), specialty=spec)
    days_from_now = max(0.0, (slot.start - now).total_seconds() / 86400)
    s -= 0.1 * days_from_now  # sooner is better
    return s


class RankableDoctor(Protocol):
    @property
    def id(self) -> uuid.UUID: ...
    @property
    def hospital_id(self) -> uuid.UUID: ...
    @property
    def branch(self) -> str | None: ...
    @property
    def gender(self) -> str | None: ...
    @property
    def languages(self) -> tuple[str, ...]: ...
    @property
    def specialty(self) -> str | None: ...


def score_doctor(d: RankableDoctor, p: Profile) -> float:
    """Same weights as score_slot minus the time terms (FR-2: doctors ranked by profile)."""
    spec = d.specialty
    s = 5 * p.w("preferred_doctor", str(d.id), specialty=spec)
    s -= 10 * p.w("avoided_doctor", str(d.id), specialty=spec)
    s += 3 * p.w("preferred_branch", d.branch, specialty=spec)
    s += 2 * p.w("preferred_hospital", str(d.hospital_id), specialty=spec)
    s += 1 * p.w("doctor_gender", d.gender, specialty=spec)
    s += 1 * p.w("doctor_language", list(d.languages), specialty=spec)
    return s
