"""Hospital adapter contract (PRD 7.4). Adapters speak external ids; the domain speaks UUIDs."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Protocol

from pydantic import BaseModel


class DoctorDTO(BaseModel):
    external_id: str
    name: str
    specialty: str | None = None
    branch: str | None = None
    gender: str | None = None
    languages: list[str] = []


class SlotDTO(BaseModel):
    doctor_external_id: str
    start: datetime  # UTC
    end: datetime  # UTC
    branch: str | None = None


class PatientDTO(BaseModel):
    id: uuid.UUID
    name: str | None = None
    phone: str | None = None
    dob: date | None = None


class AdapterError(Exception):
    """The hospital system failed or timed out (retryable)."""


class SlotTakenAtHospital(Exception):
    """The hospital system says the slot is no longer free (not retryable)."""


class HospitalAdapter(Protocol):
    async def list_doctors(self) -> list[DoctorDTO]: ...

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        """Free slots whose local start date is within [start, end] inclusive."""
        ...

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        """Returns the hospital's external_ref. Same idem_key -> same result."""
        ...

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        """Idempotent: cancelling an already-cancelled booking succeeds."""
        ...
