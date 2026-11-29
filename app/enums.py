"""Shared helper for text-stored, CHECK-constrained enum columns."""

from __future__ import annotations

import enum

from sqlalchemy import Enum


def status_enum(enum_cls: type[enum.StrEnum], name: str) -> Enum:
    """Store the enum as text (PRD 8.1) but let the DB reject anything outside the enum.

    `validate_strings=True` also rejects unknown plain strings on the Python side, so a
    lowercase 'confirmed' can never bypass the case-sensitive `uq_active_slot` predicate.
    """
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        length=max(len(m.value) for m in enum_cls),
    )
