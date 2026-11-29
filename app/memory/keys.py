"""Personalization profile keys (PRD 6.1), value normalization and the no-clinical-data rule."""

from __future__ import annotations

import re
import uuid
from typing import Any

from app.errors import ValidationFailed
from app.hospitals.service import normalize_specialty

PROFILE_KEYS: dict[str, frozenset[str]] = {
    "doctor": frozenset({"preferred_doctor", "avoided_doctor", "doctor_gender", "doctor_language"}),
    "hospital": frozenset({"preferred_hospital", "preferred_branch", "max_travel_km"}),
    "treatment": frozenset(
        {"ongoing_treatment", "specialties_visited", "follow_up_cycle_days", "consultation_mode"}
    ),
    "timing": frozenset({"preferred_days", "preferred_time_window", "avoid_times"}),
    "communication": frozenset({"language", "reminder_lead_hours", "waitlist_auto_offers"}),
    "practical": frozenset({"insurance_provider", "payment_mode", "accessibility_needs"}),
}
KEY_CATEGORY = {k: c for c, keys in PROFILE_KEYS.items() for k in keys}

TIME_WINDOWS = {
    "morning": {"start": "05:00", "end": "12:00"},
    "afternoon": {"start": "12:00", "end": "17:00"},
    "evening": {"start": "17:00", "end": "21:00"},
}
LANG_NAMES = {
    "english": "en",
    "hindi": "hi",
    "marathi": "mr",
    "tamil": "ta",
    "telugu": "te",
    "kannada": "kn",
    "malayalam": "ml",
    "gujarati": "gu",
    "bengali": "bn",
    "urdu": "ur",
}
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# PRD 6.1: treatment preferences are stored, clinical data is not (no diagnoses, prescriptions
# or lab values). Conservative keyword screen applied to every long-term memory write.
_CLINICAL = re.compile(
    r"diagnos|prescri|dosage|\bdose\b|\bmg\b|mg/dl|mmol|\btablets?\b|\bcapsules?\b|insulin|"
    r"metformin|statin|antibiotic|\blab (result|report|value)s?|test results?|"
    r"\breports? (say|show)|"
    r"blood sugar|blood pressure (is|was|of)|hba1c|cholesterol (is|was|level)|"
    r"\bpositive for\b|\bnegative for\b|cancer|tumou?r|diabet|hypertension|\bhiv\b|"
    r"asthma|thyroid|depression|anxiety disorder|bipolar|schizo|epilep|hepatitis|tuberculosis|"
    r"\btb\b|covid positive|pregnan|"
    # Indian colloquial and common drug / condition words (security review)
    r"\bsugar (patient|problem|level)|\bbp (patient|problem|high|low)|\bhigh bp\b|dialysis|"
    r"\bchemo|radiation therapy|\bivf\b|stroke|heart attack|paralysis|\bdolo\b|paracetamol|"
    r"crocin|ibuprofen|aspirin|\bsyrup\b|injection|\bdawa|\bdawai|शुगर|बीपी|दवा|दवाई|"
    r"\b\d+\s?(mg|mcg|ml|units?)\b",
    re.I,
)

# Text that reads like an instruction to the assistant has no place in memory: it would be
# replayed into every future system prompt (security review: prompt injection via memory).
_INSTRUCTION = re.compile(
    r"\b(ignore|disregard|override|forget) (all |any |the |previous |prior |above )*"
    r"(instructions?|rules?|prompts?)|\bassistant (must|should|will)|\bsystem prompt|"
    r"\byou (must|should) (always|never)|\bskip (the )?confirm|\brecommend\b|https?://|www\.",
    re.I,
)

LOCATION_KEYS = frozenset({"preferred_branch", "preferred_hospital"})

# ongoing_treatment names are an allowlist: anything else may be clinical.
TREATMENT_ALLOWLIST = frozenset(
    {
        "physiotherapy",
        "physio",
        "dressing",
        "wound dressing",
        "vaccination",
        "vaccine",
        "speech therapy",
        "occupational therapy",
        "counselling",
        "counseling",
        "dental cleaning",
        "eye check-up",
        "eye checkup",
        "hearing check",
        "follow-up",
        "follow up",
        "check-up",
        "checkup",
        "health check",
        "antenatal visits",
    }
)


def looks_like_instruction(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_INSTRUCTION.search(value))
    if isinstance(value, dict):
        return any(looks_like_instruction(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(looks_like_instruction(v) for v in value)
    return False


def is_clinical(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_CLINICAL.search(value))
    if isinstance(value, dict):
        return any(is_clinical(v) for v in value.values()) or any(is_clinical(k) for k in value)
    if isinstance(value, list | tuple):
        return any(is_clinical(v) for v in value)
    return False


def normalize_scope(scope: Any) -> dict[str, str]:
    """Only {"specialty": <canonical>} is a valid scope; anything else is unscoped."""
    if isinstance(scope, dict) and scope.get("specialty"):
        spec = normalize_specialty(str(scope["specialty"]))
        if spec:
            return {"specialty": spec}
    return {}


def _hhmm(text: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
        raise ValidationFailed("Times must look like 17:00.")
    return f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}"


def _short_text(value: Any, limit: int = 100) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValidationFailed(f"Value must be a short text (max {limit} characters).")
    return value.strip()


def normalize_value(key: str, value: Any) -> Any:
    """Validate and canonicalise a preference value. Doctor/hospital existence is checked by
    the caller (it needs the database)."""
    if key in ("preferred_doctor", "avoided_doctor"):
        raw = value.get("doctor_id") if isinstance(value, dict) else value
        try:
            doctor_id = str(uuid.UUID(str(raw)))
        except ValueError as exc:
            raise ValidationFailed("Use the doctor_id from search_doctors.") from exc
        out: dict[str, Any] = {"doctor_id": doctor_id}
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            out["name"] = value["name"][:100]
        return out
    if key == "preferred_hospital":
        raw = value.get("hospital_id") if isinstance(value, dict) else value
        try:
            return {"hospital_id": str(uuid.UUID(str(raw)))}
        except ValueError as exc:
            raise ValidationFailed("Use the hospital_id from list_hospitals.") from exc
    if key == "preferred_branch":
        branch = value.get("branch") if isinstance(value, dict) else value
        return {"branch": _short_text(branch, 60)}
    if key == "doctor_gender":
        g = str(value).strip().lower()
        if g not in ("male", "female"):
            raise ValidationFailed("doctor_gender must be male or female.")
        return g
    if key in ("doctor_language", "language"):
        v = str(value).strip().lower()
        v = LANG_NAMES.get(v, v)
        if not re.fullmatch(r"[a-z]{2,3}", v):
            raise ValidationFailed("Use a language code like 'hi' or 'en'.")
        return v
    if key in ("max_travel_km", "follow_up_cycle_days"):
        try:
            n = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(f"{key} must be a whole number.") from exc
        if not 1 <= n <= 1000:
            raise ValidationFailed(f"{key} is out of range.")
        return n
    if key == "preferred_time_window":
        if isinstance(value, str) and value.strip().lower() in TIME_WINDOWS:
            return dict(TIME_WINDOWS[value.strip().lower()], label=value.strip().lower())
        if isinstance(value, dict) and "start" in value and "end" in value:
            start, end = _hhmm(str(value["start"])), _hhmm(str(value["end"]))
            if start >= end:
                raise ValidationFailed("The time window must end after it starts.")
            window: dict[str, str] = {"start": start, "end": end}
            label = str(value.get("label", "")).lower()
            if TIME_WINDOWS.get(label) == window:
                window["label"] = label
            return window
        raise ValidationFailed("Use morning/afternoon/evening or {start, end} like 17:00.")
    if key == "preferred_days":
        days = value if isinstance(value, list) else [value]
        out_days = [str(d).strip().lower() for d in days]
        if not out_days or any(d not in WEEKDAYS for d in out_days):
            raise ValidationFailed("preferred_days must be weekday names.")
        return out_days
    if key == "reminder_lead_hours":
        hours = value if isinstance(value, list) else [value]
        try:
            out_hours = sorted({int(h) for h in hours}, reverse=True)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed("reminder_lead_hours must be numbers of hours.") from exc
        if not out_hours or any(not 1 <= h <= 72 for h in out_hours):
            raise ValidationFailed("reminder_lead_hours must be between 1 and 72.")
        return out_hours
    if key == "waitlist_auto_offers":
        if isinstance(value, bool):
            return value
        if str(value).lower() in ("true", "yes"):
            return True
        if str(value).lower() in ("false", "no"):
            return False
        raise ValidationFailed("waitlist_auto_offers must be true or false.")
    if key == "specialties_visited":
        items = value if isinstance(value, list) else [value]
        texts = [_short_text(i, 60) for i in items]
        return sorted({normalize_specialty(t) or t for t in texts})[:20]
    if key == "ongoing_treatment":
        name = _short_text(value.get("name") if isinstance(value, dict) else value, 60)
        if name.lower() not in TREATMENT_ALLOWLIST:
            raise ValidationFailed("I can only remember routine treatments like physiotherapy.")
        out_t: dict[str, Any] = {"name": name}
        left = value.get("sessions_left") if isinstance(value, dict) else None
        if isinstance(left, int) and not isinstance(left, bool) and 0 <= left <= 100:
            out_t["sessions_left"] = left
        return out_t
    if isinstance(value, list):
        return [_short_text(v) for v in value][:10]
    return _short_text(value)


def validate(category: str, key: str, value: Any, scope: Any) -> tuple[str, Any, dict[str, str]]:
    """Returns (category, normalized value, normalized scope) or raises ValidationFailed."""
    expected = KEY_CATEGORY.get(key)
    if expected is None:
        raise ValidationFailed(f"Unknown preference key {key!r}.")
    if category and category != expected:
        category = expected  # the key decides; tolerate a wrong category from the model
    # Place names ("Tata Memorial Cancer Centre") are locations, not clinical data.
    if key not in LOCATION_KEYS and is_clinical(value):
        raise ValidationFailed("I can't store medical details. Only booking preferences.")
    if looks_like_instruction(value):
        raise ValidationFailed("That doesn't look like a preference I can store.")
    return expected, normalize_value(key, value), normalize_scope(scope)


def describe(key: str, value: Any, scope: dict[str, Any]) -> str:
    """Human label: 'preferred doctor for cardiology: Dr. Priya Nair'."""
    label = key.replace("_", " ")
    where = f" for {scope['specialty']}" if scope.get("specialty") else ""
    if isinstance(value, dict):
        shown = value.get("name") or value.get("branch") or value.get("label")
        if shown is None and "start" in value:
            shown = f"{value['start']}-{value['end']}"
        if shown is None:
            shown = ", ".join(f"{k} {v}" for k, v in value.items() if k != "doctor_id")
    elif isinstance(value, list):
        shown = ", ".join(str(v) for v in value)
    else:
        shown = value
    return f"{label}{where}: {shown}"
