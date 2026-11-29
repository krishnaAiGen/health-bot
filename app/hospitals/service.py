"""Read-side directory of hospitals, channels and doctors."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import NotFound
from app.hospitals.models import Channel, Doctor, Hospital

# Lay words a patient uses -> the specialty stored on `doctors.specialty`.
SPECIALTY_SYNONYMS: dict[str, str] = {
    "cardiology": "cardiology",
    "cardiologist": "cardiology",
    "cardiac": "cardiology",
    "heart": "cardiology",
    "orthopedics": "orthopedics",
    "orthopaedics": "orthopedics",
    "orthopedic": "orthopedics",
    "ortho": "orthopedics",
    "bone": "orthopedics",
    "bones": "orthopedics",
    "joint": "orthopedics",
    "dermatology": "dermatology",
    "dermatologist": "dermatology",
    "skin": "dermatology",
    "pediatrics": "pediatrics",
    "paediatrics": "pediatrics",
    "pediatrician": "pediatrics",
    "child": "pediatrics",
    "children": "pediatrics",
    "kids": "pediatrics",
    "gynecology": "gynecology",
    "gynaecology": "gynecology",
    "gynecologist": "gynecology",
    "gynae": "gynecology",
    "general medicine": "general medicine",
    "general physician": "general medicine",
    "physician": "general medicine",
    "gp": "general medicine",
    "fever": "general medicine",
}


def normalize_specialty(text: str | None) -> str | None:
    if not text:
        return None
    t = text.strip().lower()
    if t in SPECIALTY_SYNONYMS:
        return SPECIALTY_SYNONYMS[t]
    for word in re.findall(r"[a-z]+", t):
        if word in SPECIALTY_SYNONYMS:
            return SPECIALTY_SYNONYMS[word]
    return t


@dataclass(frozen=True)
class HospitalView:
    id: uuid.UUID
    name: str
    city: str | None
    timezone: str
    emergency_number: str | None


@dataclass(frozen=True)
class DoctorView:
    id: uuid.UUID
    hospital_id: uuid.UUID
    hospital_name: str
    timezone: str
    external_id: str
    name: str
    specialty: str | None
    branch: str | None
    gender: str | None
    languages: tuple[str, ...]


def _hview(h: Hospital) -> HospitalView:
    return HospitalView(h.id, h.name, h.city, h.timezone, h.emergency_number)


def _dview(d: Doctor, h: Hospital) -> DoctorView:
    return DoctorView(
        id=d.id,
        hospital_id=h.id,
        hospital_name=h.name,
        timezone=h.timezone,
        external_id=d.external_id,
        name=d.name or d.external_id,
        specialty=d.specialty,
        branch=d.branch,
        gender=d.gender,
        languages=tuple(d.languages or ()),
    )


class Directory:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get_hospital(self, hospital_id: uuid.UUID) -> HospitalView:
        async with self._sessions() as s:
            h = await s.get(Hospital, hospital_id)
            if h is None:
                raise NotFound("I couldn't find that hospital.")
            return _hview(h)

    async def hospital_for_channel(self, channel_id: str) -> HospitalView | None:
        """None for a network number that serves every hospital (or an unknown channel)."""
        async with self._sessions() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None or ch.hospital_id is None:
                return None
            h = await s.get(Hospital, ch.hospital_id)
            return _hview(h) if h else None

    async def list_hospitals(
        self, *, city: str | None = None, specialty: str | None = None
    ) -> list[HospitalView]:
        stmt = select(Hospital).order_by(Hospital.name)
        if city:
            stmt = stmt.where(Hospital.city.ilike(city.strip()))
        if spec := normalize_specialty(specialty):
            stmt = stmt.where(
                Hospital.id.in_(
                    select(Doctor.hospital_id).where(Doctor.specialty == spec, Doctor.active)
                )
            )
        async with self._sessions() as s:
            return [_hview(h) for h in await s.scalars(stmt)]

    async def get_doctor(
        self,
        doctor_id: uuid.UUID,
        *,
        hospital_scope: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> DoctorView:
        """`hospital_scope` comes from graph state (the channel's hospital). A doctor outside
        it is reported as not found, so an LLM-supplied id can never reach another hospital."""
        stmt = (
            select(Doctor, Hospital)
            .join(Hospital, Hospital.id == Doctor.hospital_id)
            .where(Doctor.id == doctor_id)
        )
        if hospital_scope is not None:
            stmt = stmt.where(Doctor.hospital_id == hospital_scope)
        if not include_inactive:
            stmt = stmt.where(Doctor.active)
        async with self._sessions() as s:
            row = (await s.execute(stmt)).first()
        if row is None:
            raise NotFound("I couldn't find that doctor.")
        return _dview(row[0], row[1])

    async def search_doctors(
        self,
        *,
        hospital_ids: list[uuid.UUID] | None,
        specialty: str | None = None,
        name: str | None = None,
        gender: str | None = None,
        language: str | None = None,
    ) -> list[DoctorView]:
        stmt = (
            select(Doctor, Hospital)
            .join(Hospital, Hospital.id == Doctor.hospital_id)
            .where(Doctor.active)
            .order_by(Doctor.name)
        )
        if hospital_ids is not None:
            stmt = stmt.where(Doctor.hospital_id.in_(hospital_ids))
        if spec := normalize_specialty(specialty):
            stmt = stmt.where(Doctor.specialty == spec)
        if name:
            # "Dr. Sharma" / "sharma" both match "Dr. Anil Sharma"
            term = re.sub(r"^\s*dr\.?\s*", "", name.strip(), flags=re.I)
            if term:
                stmt = stmt.where(Doctor.name.ilike(f"%{_escape_like(term)}%", escape="\\"))
        if gender:
            stmt = stmt.where(Doctor.gender == gender.strip().lower())
        if language:
            stmt = stmt.where(Doctor.languages.contains([language.strip().lower()]))
        async with self._sessions() as s:
            return [_dview(d, h) for d, h in (await s.execute(stmt)).all()]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
