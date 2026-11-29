"""Demo data: 2 hospitals, 10 doctors, 14 days of mock slots, 3 patients.

Idempotent: re-running updates nothing and adds nothing if the hospitals already exist.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import new_id
from app.hospitals.models import Channel, Doctor, Hospital, MockSlot
from app.patients.models import Patient

SLOT_MINUTES = 30
MOCK_SLOT_DAYS = 14
# Clinic hours per weekday (Mon=0 .. Sat=5); Sunday closed.
MORNING = (time(9, 0), time(13, 0))
EVENING = (time(17, 0), time(20, 0))


@dataclass(frozen=True)
class DoctorSpec:
    external_id: str
    name: str
    specialty: str
    branch: str
    gender: str
    languages: tuple[str, ...]
    sessions: tuple[tuple[time, time], ...] = (MORNING, EVENING)


@dataclass(frozen=True)
class HospitalSpec:
    name: str
    city: str
    timezone: str
    emergency_number: str
    channel_id: str
    display_number: str
    doctors: tuple[DoctorSpec, ...]


HOSPITALS: tuple[HospitalSpec, ...] = (
    HospitalSpec(
        name="Lotus Multispeciality Hospital",
        city="Mumbai",
        timezone="Asia/Kolkata",
        emergency_number="112",
        channel_id="100000000000001",
        display_number="+91 22 2640 0001",
        doctors=(
            DoctorSpec("LMH-D001", "Dr. Anil Sharma", "cardiology", "Bandra", "male", ("en", "hi")),
            DoctorSpec(
                "LMH-D002", "Dr. Priya Nair", "cardiology", "Andheri", "female", ("en", "hi", "ml")
            ),
            DoctorSpec(
                "LMH-D003", "Dr. Rohan Mehta", "orthopedics", "Bandra", "male", ("en", "hi", "gu")
            ),
            DoctorSpec(
                "LMH-D004",
                "Dr. Kavita Desai",
                "dermatology",
                "Bandra",
                "female",
                ("en", "hi", "mr"),
                (EVENING,),
            ),
            DoctorSpec(
                "LMH-D005",
                "Dr. Imran Khan",
                "general medicine",
                "Andheri",
                "male",
                ("en", "hi", "ur"),
            ),
        ),
    ),
    HospitalSpec(
        name="Cauvery Care Hospital",
        city="Bengaluru",
        timezone="Asia/Kolkata",
        emergency_number="112",
        channel_id="100000000000002",
        display_number="+91 80 4000 0001",
        doctors=(
            DoctorSpec(
                "CCH-D001",
                "Dr. Lakshmi Rao",
                "pediatrics",
                "Koramangala",
                "female",
                ("en", "kn", "te"),
            ),
            DoctorSpec(
                "CCH-D002",
                "Dr. Suresh Iyer",
                "cardiology",
                "Whitefield",
                "male",
                ("en", "ta", "kn"),
            ),
            DoctorSpec(
                "CCH-D003",
                "Dr. Meera Pillai",
                "gynecology",
                "Koramangala",
                "female",
                ("en", "hi", "ml"),
                (MORNING,),
            ),
            DoctorSpec(
                "CCH-D004",
                "Dr. Arjun Reddy",
                "orthopedics",
                "Whitefield",
                "male",
                ("en", "te", "hi"),
            ),
            DoctorSpec(
                "CCH-D005",
                "Dr. Fatima Sheikh",
                "general medicine",
                "Koramangala",
                "female",
                ("en", "hi", "kn"),
            ),
        ),
    ),
)


@dataclass(frozen=True)
class PatientSpec:
    phone: str
    name: str
    gender: str
    language: str
    dob: date


PATIENTS: tuple[PatientSpec, ...] = (
    PatientSpec("+919800000001", "Asha Verma", "female", "en", date(1988, 4, 12)),
    PatientSpec("+919800000002", "Rahul Bose", "male", "hi", date(1975, 9, 30)),
    PatientSpec("+919800000003", "Neha Kulkarni", "female", "en", date(1996, 1, 5)),
)


def generate_slot_starts(
    spec: DoctorSpec, tz: ZoneInfo, first_day: date, days: int = MOCK_SLOT_DAYS
) -> list[datetime]:
    """Slot start times (UTC) for `days` days from `first_day`, in the hospital's local hours."""
    starts: list[datetime] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        if day.weekday() == 6:  # Sunday closed
            continue
        for session_start, session_end in spec.sessions:
            cursor = datetime.combine(day, session_start, tzinfo=tz)
            end = datetime.combine(day, session_end, tzinfo=tz)
            while cursor + timedelta(minutes=SLOT_MINUTES) <= end:
                starts.append(cursor.astimezone(UTC))
                cursor += timedelta(minutes=SLOT_MINUTES)
    return starts


@dataclass
class SeedSummary:
    hospitals: int = 0
    doctors: int = 0
    slots: int = 0
    patients: int = 0
    skipped: bool = False


async def seed_demo_data(session: AsyncSession, *, today: date | None = None) -> SeedSummary:
    """Insert demo data unless it already exists. Commits on success."""
    summary = SeedSummary()
    existing = await session.scalar(select(func.count()).select_from(Hospital))
    if existing:
        summary.skipped = True
        return summary

    for hspec in HOSPITALS:
        tz = ZoneInfo(hspec.timezone)
        first_day = today or datetime.now(tz).date()
        hospital_id: uuid.UUID = new_id()
        session.add(
            Hospital(
                id=hospital_id,
                name=hspec.name,
                city=hspec.city,
                timezone=hspec.timezone,
                adapter_type="mock",
                adapter_config=None,
                emergency_number=hspec.emergency_number,
            )
        )
        await (
            session.flush()
        )  # dependants below reference hospital_id; no ORM relationships declared
        session.add(
            Channel(
                id=hspec.channel_id, hospital_id=hospital_id, display_number=hspec.display_number
            )
        )
        summary.hospitals += 1
        for dspec in hspec.doctors:
            session.add(
                Doctor(
                    hospital_id=hospital_id,
                    external_id=dspec.external_id,
                    name=dspec.name,
                    specialty=dspec.specialty,
                    branch=dspec.branch,
                    gender=dspec.gender,
                    languages=list(dspec.languages),
                )
            )
            summary.doctors += 1
            for start in generate_slot_starts(dspec, tz, first_day):
                session.add(
                    MockSlot(
                        hospital_id=hospital_id,
                        doctor_external_id=dspec.external_id,
                        slot_start=start,
                        slot_end=start + timedelta(minutes=SLOT_MINUTES),
                    )
                )
                summary.slots += 1

    for pspec in PATIENTS:
        session.add(
            Patient(
                phone=pspec.phone,
                name=pspec.name,
                gender=pspec.gender,
                preferred_language=pspec.language,
                dob=pspec.dob,
                memory_consent=None,
            )
        )
        summary.patients += 1

    await session.commit()
    return summary
