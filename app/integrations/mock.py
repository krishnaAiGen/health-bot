"""MockAdapter: the hospital schedule lives in the `mock_slots` table (dev and tests)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.hospitals.models import Doctor, MockSlot
from app.integrations.base import DoctorDTO, PatientDTO, SlotDTO, SlotTakenAtHospital


class MockAdapter:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], hospital_id: uuid.UUID, timezone: str
    ) -> None:
        self._sessions = sessions
        self._hospital_id = hospital_id
        self._tz = ZoneInfo(timezone)

    async def list_doctors(self) -> list[DoctorDTO]:
        async with self._sessions() as s:
            rows = await s.scalars(
                select(Doctor).where(Doctor.hospital_id == self._hospital_id, Doctor.active)
            )
            return [
                DoctorDTO(
                    external_id=d.external_id,
                    name=d.name or d.external_id,
                    specialty=d.specialty,
                    branch=d.branch,
                    gender=d.gender,
                    languages=list(d.languages or []),
                )
                for d in rows
            ]

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        lo = datetime.combine(start, time.min, tzinfo=self._tz)
        hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=self._tz)
        async with self._sessions() as s:
            branch = await s.scalar(
                select(Doctor.branch).where(
                    Doctor.hospital_id == self._hospital_id, Doctor.external_id == doctor_ext_id
                )
            )
            rows = await s.scalars(
                select(MockSlot)
                .where(
                    MockSlot.hospital_id == self._hospital_id,
                    MockSlot.doctor_external_id == doctor_ext_id,
                    MockSlot.slot_start >= lo,
                    MockSlot.slot_start < hi,
                    MockSlot.booked_ref.is_(None),
                )
                .order_by(MockSlot.slot_start)
            )
            return [
                SlotDTO(
                    doctor_external_id=r.doctor_external_id,
                    start=r.slot_start,
                    end=r.slot_end,
                    branch=branch,
                )
                for r in rows
            ]

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        ref = f"MOCK-{idem_key}"
        async with self._sessions() as s:
            claimed = await s.scalar(
                update(MockSlot)
                .where(
                    MockSlot.hospital_id == self._hospital_id,
                    MockSlot.doctor_external_id == slot.doctor_external_id,
                    MockSlot.slot_start == slot.start,
                    MockSlot.booked_ref.is_(None),
                )
                .values(booked_ref=ref)
                .returning(MockSlot.id)
            )
            if claimed is None:
                current = await s.scalar(
                    select(MockSlot.booked_ref).where(
                        MockSlot.hospital_id == self._hospital_id,
                        MockSlot.doctor_external_id == slot.doctor_external_id,
                        MockSlot.slot_start == slot.start,
                    )
                )
                if current != ref:  # someone else has it, or the slot does not exist
                    raise SlotTakenAtHospital(slot.start.isoformat())
            await s.commit()
        return ref

    async def find_booking(self, idem_key: str) -> str | None:
        ref = f"MOCK-{idem_key}"
        async with self._sessions() as s:
            found = await s.scalar(
                select(MockSlot.booked_ref).where(
                    MockSlot.hospital_id == self._hospital_id, MockSlot.booked_ref == ref
                )
            )
        return found

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        async with self._sessions() as s:
            await s.execute(
                update(MockSlot)
                .where(
                    MockSlot.hospital_id == self._hospital_id, MockSlot.booked_ref == external_ref
                )
                .values(booked_ref=None)
            )
            await s.commit()
