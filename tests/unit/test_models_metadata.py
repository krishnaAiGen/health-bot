"""Static checks on the SQLAlchemy metadata against PRD 8.1 (no database needed)."""

from __future__ import annotations

import uuid

from sqlalchemy import DateTime

from app.db import Base, new_id
from app.memory.models import EMBEDDING_DIM
from app.models import __all__ as exported_models

PRD_TABLES = {
    "hospitals",
    "channels",
    "doctors",
    "patients",
    "patient_relations",
    "appointments",
    "patient_preferences",
    "patient_preference_history",
    "memory_notes",
    "pending_actions",
    "waitlist_entries",
    "waitlist_offers",
    "doc_chunks",
    "scheduled_jobs",
    "outbox",
    "message_log",
    "processed_events",
    "handoff_tickets",
    "audit_log",
}
EXTRA_TABLES = {"mock_slots"}  # docs/decisions.md: in-DB fake schedule for MockAdapter


def test_metadata_contains_every_prd_table() -> None:
    assert PRD_TABLES <= set(Base.metadata.tables)


def test_only_recorded_extra_tables_exist() -> None:
    assert set(Base.metadata.tables) - PRD_TABLES == EXTRA_TABLES


def test_app_models_exports_one_class_per_table() -> None:
    assert len([n for n in exported_models if n != "Base"]) == len(Base.metadata.tables)


def test_every_datetime_column_is_timezone_aware() -> None:
    naive = [
        f"{table.name}.{col.name}"
        for table in Base.metadata.tables.values()
        for col in table.columns
        if isinstance(col.type, DateTime) and not col.type.timezone
    ]
    assert naive == []


def test_every_table_has_a_primary_key() -> None:
    missing = [t.name for t in Base.metadata.tables.values() if not t.primary_key.columns]
    assert missing == []


def test_processed_events_primary_key_is_event_id_and_consumer() -> None:
    pk = Base.metadata.tables["processed_events"].primary_key.columns
    assert {c.name for c in pk} == {"event_id", "consumer"}


def test_patient_relations_primary_key_is_guardian_and_dependant() -> None:
    pk = Base.metadata.tables["patient_relations"].primary_key.columns
    assert {c.name for c in pk} == {"guardian_id", "dependant_id"}


def test_vector_columns_are_1536_dims() -> None:
    for table in ("memory_notes", "doc_chunks"):
        col = Base.metadata.tables[table].columns["embedding"]
        assert getattr(col.type, "dim", None) == EMBEDDING_DIM == 1536, table


def _cascading_fks() -> set[str]:
    return {
        f"{fk.parent.table.name}.{fk.parent.name}"
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.ondelete and fk.ondelete.upper() == "CASCADE"
    }


def test_prd_required_cascades_from_patients_are_declared() -> None:
    assert {"patient_preferences.patient_id", "memory_notes.patient_id"} <= _cascading_fks()


def test_appointments_never_cascade_on_patient_delete() -> None:
    """Hospital records survive erasure (docs/decisions.md): appointments get re-pointed."""
    assert not any(fk.startswith("appointments.") for fk in _cascading_fks())


def test_active_slot_index_is_declared_partial_and_unique() -> None:
    indexes = Base.metadata.tables["appointments"].indexes
    idx = next(i for i in indexes if i.name == "uq_active_slot")
    assert idx.unique
    assert [c.name for c in idx.columns] == ["doctor_id", "slot_start"]
    assert "HELD" in idx.dialect_options["postgresql"]["where"]
    assert "CONFIRMED" in idx.dialect_options["postgresql"]["where"]


def test_unique_constraints_required_by_prd_are_declared() -> None:
    def unique_sets(table: str) -> set[frozenset[str]]:
        t = Base.metadata.tables[table]
        sets = {
            frozenset(c.name for c in cons.columns)
            for cons in t.constraints
            if cons.__class__.__name__ == "UniqueConstraint"
        }
        sets |= {frozenset([c.name]) for c in t.columns if c.unique}
        return sets

    assert frozenset(["phone"]) in unique_sets("patients")
    assert frozenset(["action_id"]) in unique_sets("appointments")
    assert frozenset(["dedupe_key"]) in unique_sets("scheduled_jobs")
    assert frozenset(["wa_message_id"]) in unique_sets("message_log")
    assert frozenset(["hospital_id", "external_id"]) in unique_sets("doctors")
    assert frozenset(["patient_id", "category", "key", "scope"]) in unique_sets(
        "patient_preferences"
    )


def test_new_id_is_uuid_version_7() -> None:
    value = new_id()
    assert isinstance(value, uuid.UUID)
    assert value.version == 7


def test_new_id_is_time_ordered() -> None:
    ids = [new_id() for _ in range(200)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 200
