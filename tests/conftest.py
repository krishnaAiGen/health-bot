"""Shared fixtures. Integration fixtures start Postgres (pgvector) and Redis via testcontainers,
run Alembic migrations once per session, and point the app settings at the containers."""

from __future__ import annotations

import os

# Tests never call real LLMs, embeddings, WhatsApp or Twilio (CLAUDE.md), even when the
# developer's .env holds real keys: environment variables win over .env in pydantic-settings,
# so blank every external credential before anything reads settings. ENV=test also keeps the
# fail-closed prod default from tripping at import time in a checkout without a .env.
os.environ["ENV"] = "test"
for _secret in (
    "OPENROUTER_API_KEY",
    "LANGSMITH_API_KEY",
    "WA_APP_SECRET",
    "WA_ACCESS_TOKEN",
    "WA_VERIFY_TOKEN",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_WHATSAPP_FROM",
    "TWILIO_WEBHOOK_URL",
    "TWILIO_CONTENT_SID_BUTTONS1",
    "TWILIO_CONTENT_SID_BUTTONS2",
    "TWILIO_CONTENT_SID_BUTTONS3",
    "OWNER_WHATSAPP_TO",
):
    os.environ[_secret] = ""
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from alembic.config import Config
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import db as app_db
from app import redis as app_redis
from app.appointments.models import Appointment, AppointmentStatus
from app.config import get_settings
from app.hospitals.models import Doctor, Hospital
from app.patients.models import Patient
from tests.helpers import Services, World, build_services, build_world


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "integration" in str(item.path):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def docker_services() -> Iterator[dict[str, str]]:
    """Start Postgres + Redis containers, migrate, and expose their URLs."""
    try:
        from testcontainers.community.postgres import PostgresContainer
        from testcontainers.community.redis import RedisContainer
    except ImportError:  # pragma: no cover
        pytest.skip("testcontainers not installed")

    try:
        pg = PostgresContainer("pgvector/pgvector:pg16", driver="asyncpg")
        pg.start()
    except Exception as exc:
        pytest.skip(f"Docker not available: {exc}")
    redis_c = RedisContainer("redis:7-alpine")
    redis_c.start()
    try:
        db_url = pg.get_connection_url()
        redis_url = f"redis://{redis_c.get_container_host_ip()}:{redis_c.get_exposed_port(6379)}/0"

        os.environ["ENV"] = "test"
        os.environ["DATABASE_URL"] = db_url
        os.environ["REDIS_URL"] = redis_url
        get_settings.cache_clear()

        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", db_url)
        command.upgrade(cfg, "head")

        yield {"db_url": db_url, "redis_url": redis_url}
    finally:
        redis_c.stop()
        pg.stop()


@pytest.fixture
async def db_session(docker_services: dict[str, str]) -> AsyncIterator[AsyncSession]:
    """A fresh session per test on a clean database (all tables truncated afterwards)."""
    engine = create_async_engine(docker_services["db_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    async with engine.begin() as conn:
        tables = ", ".join(f'"{t}"' for t in app_db.Base.metadata.tables)
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await engine.dispose()


@pytest.fixture
async def redis_client(docker_services: dict[str, str]) -> AsyncIterator[Redis]:
    client: Redis = Redis.from_url(docker_services["redis_url"], decode_responses=True)
    await client.flushdb()
    yield client
    await client.aclose()


@pytest.fixture
async def app_runtime(docker_services: dict[str, str]) -> AsyncIterator[None]:
    """Reset the app's module-level settings/engine/redis so they bind to the test containers.

    Settings are re-read from the environment on both sides of the test, so a test may
    monkeypatch DATABASE_URL / REDIS_URL without leaking into later tests."""
    get_settings.cache_clear()
    await app_db.dispose_engine()
    await app_redis.close_redis()
    yield
    await app_db.dispose_engine()
    await app_redis.close_redis()
    get_settings.cache_clear()


@pytest.fixture
def closed_port() -> int:
    """A localhost TCP port that nothing is listening on (connections are refused at once)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


# ---------------------------------------------------------------------------
# Row factories. They only flush (never commit) so the per-test TRUNCATE stays cheap and
# a test can assert on IntegrityError without leaving a broken transaction behind.
# ---------------------------------------------------------------------------

SLOT_START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@dataclass
class RowFactory:
    session: AsyncSession
    _seq: int = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    async def hospital(self, **overrides: object) -> Hospital:
        row = Hospital(
            name=f"Hospital {self._next()}",
            city="Mumbai",
            timezone="Asia/Kolkata",
            adapter_type="mock",
            emergency_number="+91 22 0000 0000",
        )
        for k, v in overrides.items():
            setattr(row, k, v)
        self.session.add(row)
        await self.session.flush()
        return row

    async def doctor(self, hospital: Hospital | None = None, **overrides: object) -> Doctor:
        hospital = hospital or await self.hospital()
        n = self._next()
        row = Doctor(
            hospital_id=hospital.id,
            external_id=f"EXT-{n}",
            name=f"Dr. {n}",
            specialty="cardiology",
            branch="Bandra",
            gender="female",
            languages=["en"],
        )
        for k, v in overrides.items():
            setattr(row, k, v)
        self.session.add(row)
        await self.session.flush()
        return row

    async def patient(self, **overrides: object) -> Patient:
        n = self._next()
        row = Patient(phone=f"+9198000{n:05d}", name=f"Patient {n}", preferred_language="en")
        for k, v in overrides.items():
            setattr(row, k, v)
        self.session.add(row)
        await self.session.flush()
        return row

    async def appointment(
        self,
        *,
        doctor: Doctor,
        patient: Patient | None = None,
        status: str = AppointmentStatus.CONFIRMED,
        slot_start: datetime = SLOT_START,
        **overrides: object,
    ) -> Appointment:
        patient = patient or await self.patient()
        row = Appointment(
            patient_id=patient.id,
            booked_by=patient.id,
            doctor_id=doctor.id,
            hospital_id=doctor.hospital_id,
            slot_start=slot_start,
            slot_end=slot_start + timedelta(minutes=30),
            status=str(status),
            action_id=uuid.uuid4(),
        )
        for k, v in overrides.items():
            setattr(row, k, v)
        self.session.add(row)
        await self.session.flush()
        return row


@pytest.fixture
def factory(db_session: AsyncSession) -> RowFactory:
    return RowFactory(db_session)


# ---------------------------------------------------------------------------
# Phase 2+: committed-data fixtures for services that own their transactions.
# ---------------------------------------------------------------------------


@pytest.fixture
async def sessions(
    docker_services: dict[str, str],
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory for services under test; every table is truncated afterwards."""
    engine = create_async_engine(docker_services["db_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    async with engine.begin() as conn:
        tables = ", ".join(f'"{t}"' for t in app_db.Base.metadata.tables)
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await engine.dispose()


@pytest.fixture
async def world(sessions: async_sessionmaker[AsyncSession]) -> World:
    return await build_world(sessions)


@pytest.fixture
def services(sessions: async_sessionmaker[AsyncSession], redis_client: Redis) -> Services:
    return build_services(sessions, redis_client)
