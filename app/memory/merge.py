"""Preference merge rules and decay (PRD 6.3). Pure functions; the service applies them."""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.memory.models import PreferenceSource

DECAY_AFTER = timedelta(days=180)
DECAY_PER_MONTH = 0.8
MIN_READ_CONFIDENCE = 0.3
PROMPT_CONFIDENCE = 0.6
MAX_INFERRED_CONFIDENCE = 0.95
REINFORCE_STEP = 0.1


class Action(enum.StrEnum):
    INSERT = "insert"
    OVERWRITE = "overwrite"  # explicit statement replaces whatever was there
    REINFORCE = "reinforce"  # same value seen again
    REPLACE = "replace"  # stronger inference replaces a weaker conflicting inference
    SKIP = "skip"


@dataclass(frozen=True)
class Current:
    value: Any
    source: PreferenceSource
    confidence: float  # already decayed
    evidence_count: int


@dataclass(frozen=True)
class Incoming:
    value: Any
    source: PreferenceSource
    confidence: float


@dataclass(frozen=True)
class Decision:
    action: Action
    value: Any = None
    source: PreferenceSource | None = None
    confidence: float = 0.0
    evidence_count: int = 1

    @property
    def writes_history(self) -> bool:
        """Every change of value or source is recorded (PRD 6.3). Pure reinforcement of the
        same value only refreshes confidence and evidence."""
        return self.action in (Action.INSERT, Action.OVERWRITE, Action.REPLACE)


def same_value(a: Any, b: Any) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        for ident in ("doctor_id", "hospital_id"):
            if ident in a or ident in b:
                return a.get(ident) == b.get(ident)
        if "branch" in a or "branch" in b:
            return str(a.get("branch", "")).lower() == str(b.get("branch", "")).lower()
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def merge(current: Current | None, new: Incoming) -> Decision:
    if new.source == PreferenceSource.EXPLICIT:
        evidence = (
            (current.evidence_count + 1) if current and same_value(current.value, new.value) else 1
        )
        action = Action.INSERT if current is None else Action.OVERWRITE
        return Decision(action, new.value, PreferenceSource.EXPLICIT, 1.0, evidence)

    if current is None:
        return Decision(
            Action.INSERT,
            new.value,
            PreferenceSource.INFERRED,
            min(new.confidence, MAX_INFERRED_CONFIDENCE),
            1,
        )
    if same_value(current.value, new.value):
        if current.source == PreferenceSource.EXPLICIT:
            return Decision(
                Action.REINFORCE,
                current.value,
                PreferenceSource.EXPLICIT,
                1.0,
                current.evidence_count + 1,
            )
        conf = min(MAX_INFERRED_CONFIDENCE, current.confidence + REINFORCE_STEP)
        return Decision(
            Action.REINFORCE,
            current.value,
            PreferenceSource.INFERRED,
            conf,
            current.evidence_count + 1,
        )
    # Conflicting value: inference never overrides EXPLICIT; it replaces a weaker inference.
    if current.source == PreferenceSource.INFERRED and new.confidence > current.confidence:
        return Decision(
            Action.REPLACE,
            new.value,
            PreferenceSource.INFERRED,
            min(new.confidence, MAX_INFERRED_CONFIDENCE),
            1,
        )
    return Decision(Action.SKIP)


def decayed(confidence: float, last_reinforced: datetime | None, now: datetime) -> float:
    """Not reinforced for 180 days -> x0.8 per further month (continuous)."""
    if last_reinforced is None:
        return confidence
    idle = now - last_reinforced
    if idle <= DECAY_AFTER:
        return confidence
    months = (idle - DECAY_AFTER).total_seconds() / (30 * 86400)
    return float(confidence * (DECAY_PER_MONTH**months))
