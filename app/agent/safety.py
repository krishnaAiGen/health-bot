"""Rule-based safety checks that run before the LLM (PRD 4.3 `safety`, refined in phase 8)."""

from __future__ import annotations

import re

# English, Hinglish and Hindi (Devanagari) phrases. Matched on word boundaries, lowercase.
EMERGENCY_PATTERNS = [
    r"chest (is )?(pain|pains|hurts?|hurting|tight(ness)?|pressure)",
    r"pain in (my|his|her) chest",
    r"heart attack",
    r"can'?t breathe?",
    r"cannot breathe?",
    r"unable to breathe?",
    r"not breathing",
    r"difficulty (in )?breathing",
    r"short(ness)? of breath",
    r"breathless(ness)?",
    r"unconscious",
    r"fainted",
    r"passed out",
    r"not responding",
    r"bleeding",
    r"(having|had|has) a stroke",
    r"stroke symptoms",
    r"seizures?",
    r"(having|had|has) (a )?fits?",
    r"convulsions?",
    r"overdose",
    r"suicid(e|al)",
    r"kill (myself|me)",
    r"end my life",
    r"want to die",
    r"poison(ed|ing)",
    r"(bad|serious|road) accident",
    r"seene? (mein|me) dard",
    r"saans nahi",
    r"behosh",
    r"सीने में दर्द",
    r"सांस नहीं",
    r"बेहोश",
    r"खून बह",
    r"आत्महत्या",
]
_EMERGENCY_RE = re.compile(r"(?<!\w)(" + "|".join(EMERGENCY_PATTERNS) + r")(?!\w)", re.I)

MEDICAL_ADVICE_PATTERNS = [
    r"what (medicine|medication|tablet|drug)s?",
    r"which (medicine|medication|tablet)",
    r"should i take",
    r"can i take",
    r"dosage",
    r"how much .* (take|mg)",
    r"is (it|this) serious",
    r"do i have",
    r"diagnos",
    r"what('?s| is) wrong with me",
    r"cure for",
    r"treatment for",
    r"kya dawai",
    r"कौन सी दवा",
]
_ADVICE_RE = re.compile("|".join(MEDICAL_ADVICE_PATTERNS), re.I)

EMERGENCY_REPLY = (
    "This sounds like it could be an emergency. Please call {number} right now or go to the "
    "nearest emergency department. I've also alerted our team."
)
MEDICAL_ADVICE_NOTE = (
    "The patient is asking for medical advice. Say kindly that you can't give medical advice "
    "or diagnoses, and offer to book a doctor."
)


def is_emergency(text: str | None) -> bool:
    return bool(text and _EMERGENCY_RE.search(text))


def wants_medical_advice(text: str | None) -> bool:
    return bool(text and _ADVICE_RE.search(text))
