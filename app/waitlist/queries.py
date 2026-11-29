"""Read-only waitlist queries used by other modules (the Waitlist service lands in phase 6)."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.hospitals.models import Doctor
from app.waitlist.models import WaitlistEntry, WaitlistOffer, WaitlistOfferStatus


async def declined_offer_counts(
    sessions: async_sessionmaker[AsyncSession], patient_id: uuid.UUID
) -> dict[uuid.UUID, tuple[int, str | None]]:
    """doctor_id -> (offers the patient declined, that doctor's specialty)."""
    async with sessions() as s:
        rows = await s.execute(
            select(WaitlistOffer.doctor_id, Doctor.specialty, func.count())
            .join(WaitlistEntry, WaitlistEntry.id == WaitlistOffer.entry_id)
            .join(Doctor, Doctor.id == WaitlistOffer.doctor_id)
            .where(
                WaitlistEntry.patient_id == patient_id,
                WaitlistOffer.status == WaitlistOfferStatus.DECLINED,
            )
            .group_by(WaitlistOffer.doctor_id, Doctor.specialty)
        )
        return {doc: (int(n), spec) for doc, spec, n in rows.all() if doc is not None}
