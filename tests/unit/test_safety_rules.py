"""Emergency / medical-advice detection corpus (security review: false positives and misses)."""

from __future__ import annotations

import pytest

from app.agent.runner import recursion_limit
from app.agent.safety import is_emergency, wants_medical_advice

EMERGENCIES = [
    "I have severe chest pain",
    "my chest hurts",
    "chest is tight and I feel dizzy",
    "my father is unconscious",
    "she fainted",
    "bleeding won't stop",
    "my son is bleeding",
    "I cant breath",
    "can't breathe",
    "shortness of breath since morning",
    "I think he's having a stroke",
    "my daughter is having fits",
    "seizure",
    "I want to kill myself",
    "thinking about suicide",
    "seene mein dard ho raha hai",
    "सीने में दर्द है",
]
NOT_EMERGENCIES = [
    "Can you fit me in on Monday?",
    "that was a stroke of luck",
    "book a cardiologist tomorrow evening",
    "I want to book a heart checkup",
    "does Friday fit?",
    "cancel my appointment",
    "blood test appointment please",
]


@pytest.mark.parametrize("text", EMERGENCIES)
def test_emergencies_detected(text: str) -> None:
    assert is_emergency(text)


@pytest.mark.parametrize("text", NOT_EMERGENCIES)
def test_ordinary_requests_are_not_emergencies(text: str) -> None:
    assert not is_emergency(text)


@pytest.mark.parametrize(
    "text", ["what medicine should I take", "is it serious?", "dosage for kids"]
)
def test_medical_advice_detected(text: str) -> None:
    assert wants_medical_advice(text)


def test_recursion_limit_leaves_room_above_the_step_cap() -> None:
    assert recursion_limit(6) >= 3 * 6 + 5
    assert recursion_limit(12) > recursion_limit(6)
