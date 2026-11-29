"""/dev/chat endpoint (PRD 9.5) and the offline demo model the CLI falls back to."""

from __future__ import annotations

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.demo_model import DemoChatModel
from app.agent.runtime import build_deps, build_runtime
from app.appointments.models import Appointment, AppointmentStatus
from app.channel.fake_client import FakeWhatsAppClient
from app.config import get_settings
from tests.agent.conftest import Chat, make_settings
from tests.helpers import CHANNEL_ID, World


async def test_demo_model_books_end_to_end(
    sessions: async_sessionmaker[AsyncSession], redis_client: Redis, world: World
) -> None:
    wa = FakeWhatsAppClient()
    deps = build_deps(
        make_settings(),
        sessions,
        redis_client,
        wa=wa,
        llm=DemoChatModel(),
        small_llm=DemoChatModel(),
    )
    c = Chat(build_runtime(deps, InMemorySaver()), DemoChatModel(), DemoChatModel(), wa, world)  # type: ignore[arg-type]
    await deps.patients.set_consent(world.asha, True)
    sent = await c.say("book a cardiologist tomorrow evening")
    assert sent[-1].body.startswith("Here are the best options")
    sent = await c.say("1")
    assert sent[-1].kind == "buttons"
    sent = await c.tap(sent[-1].buttons[0][0])
    assert sent[-1].body.startswith("Booked:")
    async with sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.status == AppointmentStatus.CONFIRMED


async def test_dev_chat_endpoint_runs_the_graph(
    world: World, app_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post(
                "/dev/chat", json={"phone": "+919811155555", "text": "hi", "channel_id": CHANNEL_ID}
            )
            assert r.status_code == 200
            kinds = [m["kind"] for m in r.json()["sent"]]
            assert kinds == ["buttons", "text"]  # consent prompt + greeting
            r = await client.post("/dev/chat", json={"phone": "+919811155555"})
            assert r.status_code == 422


async def test_dev_chat_is_absent_outside_dev(app_runtime: None) -> None:
    from app.main import create_app

    app = create_app()  # ENV=test from the container fixture
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post("/dev/chat", json={"phone": "+919811155555", "text": "hi"})
    assert r.status_code == 404
