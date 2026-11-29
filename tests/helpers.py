"""Test world: one hospital on a fixed channel, three doctors, mock slots, two patients."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.service import AppointmentService
from app.db import new_id
from app.hospitals.models import Channel, Doctor, Hospital, MockSlot
from app.hospitals.service import Directory
from app.integrations.registry import AdapterRegistry
from app.patients.models import Patient
from app.patients.service import PatientService

TZ = ZoneInfo("Asia/Kolkata")
CHANNEL_ID = "100000000000001"
NETWORK_CHANNEL_ID = "100000000000999"
PHONE_A = "+919800000001"
PHONE_B = "+919800000002"


@dataclass
class World:
    hospital_id: uuid.UUID
    other_hospital_id: uuid.UUID
    sharma: uuid.UUID  # cardiology, Bandra, male, en/hi
    nair: uuid.UUID  # cardiology, Andheri, female, en/ml
    mehta: uuid.UUID  # orthopedics, Bandra
    iyer: uuid.UUID  # cardiology at the other hospital
    asha: uuid.UUID
    rahul: uuid.UUID
    day1: date  # first local day with slots (tomorrow)
    doctors: dict[str, uuid.UUID] = field(default_factory=dict)

    def at(self, day_offset: int, hh: int, mm: int = 0) -> datetime:
        """UTC instant for local `day1 + offset` at hh:mm (a mock slot start)."""
        local = datetime.combine(self.day1 + timedelta(days=day_offset), time(hh, mm), tzinfo=TZ)
        return local.astimezone(UTC)


SLOT_TIMES = [time(9, 0), time(9, 30), time(10, 0), time(17, 0), time(17, 30), time(18, 0)]


async def build_world(sessions: async_sessionmaker[AsyncSession], days: int = 5) -> World:
    day1 = datetime.now(TZ).date() + timedelta(days=1)
    async with sessions() as s:
        h = Hospital(
            id=new_id(),
            name="Lotus Hospital",
            city="Mumbai",
            timezone="Asia/Kolkata",
            adapter_type="mock",
            emergency_number="112",
        )
        h2 = Hospital(
            id=new_id(),
            name="Cauvery Hospital",
            city="Bengaluru",
            timezone="Asia/Kolkata",
            adapter_type="mock",
            emergency_number="112",
        )
        s.add_all([h, h2])
        await s.flush()
        s.add_all(
            [
                Channel(id=CHANNEL_ID, hospital_id=h.id, display_number="+91 22 0000 0001"),
                Channel(id=NETWORK_CHANNEL_ID, hospital_id=None, display_number="+91 22 0000 0999"),
            ]
        )
        specs = [
            (
                "sharma",
                h,
                "D-SHARMA",
                "Dr. Anil Sharma",
                "cardiology",
                "Bandra",
                "male",
                ["en", "hi"],
            ),
            (
                "nair",
                h,
                "D-NAIR",
                "Dr. Priya Nair",
                "cardiology",
                "Andheri",
                "female",
                ["en", "ml"],
            ),
            (
                "mehta",
                h,
                "D-MEHTA",
                "Dr. Rohan Mehta",
                "orthopedics",
                "Bandra",
                "male",
                ["en", "gu"],
            ),
            (
                "iyer",
                h2,
                "D-IYER",
                "Dr. Suresh Iyer",
                "cardiology",
                "Whitefield",
                "male",
                ["en", "ta"],
            ),
        ]
        ids: dict[str, uuid.UUID] = {}
        for key, hosp, ext, name, spec, branch, gender, langs in specs:
            d = Doctor(
                id=new_id(),
                hospital_id=hosp.id,
                external_id=ext,
                name=name,
                specialty=spec,
                branch=branch,
                gender=gender,
                languages=langs,
            )
            s.add(d)
            ids[key] = d.id
            for offset in range(days):
                for t in SLOT_TIMES:
                    start = datetime.combine(day1 + timedelta(days=offset), t, tzinfo=TZ)
                    s.add(
                        MockSlot(
                            hospital_id=hosp.id,
                            doctor_external_id=ext,
                            slot_start=start.astimezone(UTC),
                            slot_end=(start + timedelta(minutes=30)).astimezone(UTC),
                        )
                    )
        asha = Patient(id=new_id(), phone=PHONE_A, name="Asha Verma", preferred_language="en")
        rahul = Patient(id=new_id(), phone=PHONE_B, name="Rahul Bose", preferred_language="hi")
        s.add_all([asha, rahul])
        await s.commit()
    return World(
        hospital_id=h.id,
        other_hospital_id=h2.id,
        sharma=ids["sharma"],
        nair=ids["nair"],
        mehta=ids["mehta"],
        iyer=ids["iyer"],
        asha=asha.id,
        rahul=rahul.id,
        day1=day1,
        doctors=ids,
    )


@dataclass
class Services:
    sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    adapters: AdapterRegistry
    directory: Directory
    patients: PatientService
    appointments: AppointmentService


def build_services(sessions: async_sessionmaker[AsyncSession], redis: Redis) -> Services:
    adapters = AdapterRegistry(sessions)
    directory = Directory(sessions)
    patients = PatientService(sessions)
    # Fast retries in tests: a deliberately failing adapter should not sleep for seconds.
    appts = AppointmentService(sessions, redis, adapters, directory=directory, patients=patients)
    return Services(sessions, redis, adapters, directory, patients, appts)
