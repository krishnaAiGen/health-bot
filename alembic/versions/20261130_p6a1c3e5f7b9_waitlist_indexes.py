"""waitlist indexes: one pending offer per slot, one active entry per appointment

Revision ID: p6a1c3e5f7b9
Revises: 3b7d2e91c4a5
Create Date: 2026-11-30 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "p6a1c3e5f7b9"
down_revision: str | None = "3b7d2e91c4a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_waitlist_active_appointment",
        "waitlist_entries",
        ["appointment_id"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_index(
        "ix_waitlist_entries_doctor_status",
        "waitlist_entries",
        ["doctor_id", "status", "created_at"],
    )
    op.create_index(
        "uq_waitlist_pending_slot",
        "waitlist_offers",
        ["doctor_id", "slot_start"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index("ix_waitlist_offers_entry", "waitlist_offers", ["entry_id"])


def downgrade() -> None:
    op.drop_index("ix_waitlist_offers_entry", table_name="waitlist_offers")
    op.drop_index("uq_waitlist_pending_slot", table_name="waitlist_offers")
    op.drop_index("ix_waitlist_entries_doctor_status", table_name="waitlist_entries")
    op.drop_index("uq_waitlist_active_appointment", table_name="waitlist_entries")
