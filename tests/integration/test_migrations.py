"""Alembic round-trip and model/migration drift (PRD 13 phase 1 exit: migrations run clean)."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import Base


def _cfg(db_url: str) -> Config:
    """Alembic config bound to the test database through `-x db_url=` (what env.py honours)."""
    cfg = Config("alembic.ini")
    cfg.cmd_opts = argparse.Namespace(x=[f"db_url={db_url}"])
    return cfg


async def _query(db_url: str, sql: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql))
            return [tuple(r) for r in result.all()]
    finally:
        await engine.dispose()


def _public_tables(db_url: str) -> set[str]:
    rows = asyncio.run(
        _query(db_url, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    return {str(r[0]) for r in rows}


def _vector_extension_installed(db_url: str) -> bool:
    rows = asyncio.run(_query(db_url, "SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
    return bool(rows)


def _current_revision(db_url: str) -> str | None:
    rows = asyncio.run(_query(db_url, "SELECT version_num FROM alembic_version"))
    return str(rows[0][0]) if rows else None


@pytest.fixture
def migration_db(docker_services: dict[str, str]) -> Iterator[str]:
    """Yield the test DB URL and always leave the schema at head for the tests that follow."""
    url = docker_services["db_url"]
    yield url
    command.upgrade(_cfg(url), "head")


def test_downgrade_to_base_drops_every_table_and_the_vector_extension(migration_db: str) -> None:
    command.downgrade(_cfg(migration_db), "base")

    assert _public_tables(migration_db) <= {"alembic_version"}
    assert _current_revision(migration_db) is None
    assert not _vector_extension_installed(migration_db)


def test_upgrade_after_downgrade_recreates_the_full_schema_at_head(migration_db: str) -> None:
    cfg = _cfg(migration_db)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    assert set(Base.metadata.tables) <= _public_tables(migration_db)
    assert _vector_extension_installed(migration_db)
    assert _current_revision(migration_db) == ScriptDirectory.from_config(cfg).get_current_head()


def test_upgrade_at_head_is_a_no_op(migration_db: str) -> None:
    before = _current_revision(migration_db)
    command.upgrade(_cfg(migration_db), "head")
    assert _current_revision(migration_db) == before


def test_migration_matches_models_without_autogenerate_drift(
    docker_services: dict[str, str],
) -> None:
    """Every model change must be captured by a migration: autogenerate sees nothing to do."""

    def _diff(conn: Connection) -> list[object]:
        return compare_metadata(MigrationContext.configure(conn), Base.metadata)

    async def _run() -> list[object]:
        engine = create_async_engine(docker_services["db_url"])
        try:
            async with engine.connect() as conn:
                return await conn.run_sync(_diff)
        finally:
            await engine.dispose()

    diff = asyncio.run(_run())
    assert diff == [], f"models and migration differ: {diff}"
