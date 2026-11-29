"""Queries over `appointments`. Only AppointmentService calls the mutating helpers."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.models import ACTIVE_STATUSES, Appointment, AppointmentStatus
from app.hospitals.models import Doctor, Hospital


async def get(
    session: AsyncSession, appointment_id: uuid.UUID, *, lock: bool = False
) -> Appointment | None:
    stmt = select(Appointment).where(Appointment.id == appointment_id)
    if lock:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def get_by_action(session: AsyncSession, action_id: uuid.UUID) -> Appointment | None:
    return await session.scalar(select(Appointment).where(Appointment.action_id == action_id))


async def active_starts(
    session: AsyncSession, doctor_id: uuid.UUID, lo: datetime, hi: datetime
) -> set[datetime]:
    rows = await session.scalars(
        select(Appointment.slot_start).where(
            Appointment.doctor_id == doctor_id,
            Appointment.status.in_(ACTIVE_STATUSES),
            Appointment.slot_start >= lo,
            Appointment.slot_start < hi,
        )
    )
    return set(rows)


async def upcoming_with_details(
    session: AsyncSession, patient_ids: list[uuid.UUID], now: datetime
) -> list[tuple[Appointment, Doctor, Hospital]]:
    rows = await session.execute(
        select(Appointment, Doctor, Hospital)
        .join(Doctor, Doctor.id == Appointment.doctor_id)
        .join(Hospital, Hospital.id == Appointment.hospital_id)
        .where(
            Appointment.patient_id.in_(patient_ids),
            Appointment.status == AppointmentStatus.CONFIRMED,
            # an old appointment whose reschedule is still completing is not shown twice
            Appointment.rescheduled_to.is_(None),
            Appointment.slot_start >= now,
        )
        .order_by(Appointment.slot_start)
    )
    return [(a, d, h) for a, d, h in rows.all()]


async def history(
    session: AsyncSession,
    patient_id: uuid.UUID,
    *,
    limit: int = 10,
    as_of: Appointment | None = None,
) -> list[tuple[Appointment, Doctor, Hospital]]:
    """Most recent bookings that happened or are still on (memory inference). With `as_of`,
    only bookings made up to and including that one, so replaying old events never counts
    later bookings as evidence twice."""
    stmt = (
        select(Appointment, Doctor, Hospital)
        .join(Doctor, Doctor.id == Appointment.doctor_id)
        .join(Hospital, Hospital.id == Appointment.hospital_id)
        .where(
            Appointment.patient_id == patient_id,
            Appointment.status.in_((AppointmentStatus.CONFIRMED, AppointmentStatus.COMPLETED)),
        )
    )
    if as_of is not None:
        stmt = stmt.where(
            (Appointment.created_at < as_of.created_at)
            | ((Appointment.created_at == as_of.created_at) & (Appointment.id <= as_of.id))
        )
    rows = await session.execute(stmt.order_by(Appointment.slot_start.desc()).limit(limit))
    return [(a, d, h) for a, d, h in rows.all()]
