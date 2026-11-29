"""Phase 8: admin handoff + document endpoints, JWT scope, and the bot pause (PRD 9.4)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.auth import Role, issue_token
from app.admin.models import AuditLog, HandoffStatus, HandoffTicket
from app.admin.pause import pause_key
from app.admin.service import HandoffService
from app.channel.fake_client import FakeWhatsAppClient
from app.channel.models import MessageLog
from app.config import Settings, get_settings
from app.rag.models import DocChunk
from tests.helpers import CHANNEL_ID, PHONE_A, PHONE_B, World

SECRET = "phase8-test-secret-0123456789abcdef0123456789"


@dataclass
class Api:
    client: httpx.AsyncClient
    wa: FakeWhatsAppClient
    settings: Settings
    world: World

    def token(
        self, role: Role | str = Role.HELPDESK, hospitals: list[uuid.UUID] | None = None, **kw: Any
    ) -> dict[str, str]:
        hs = [self.world.hospital_id] if hospitals is None else hospitals
        tok = issue_token(self.settings, sub="staff-1", role=role, hospital_ids=hs, **kw)
        return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
async def api(
    app_runtime: None,
    monkeypatch: pytest.MonkeyPatch,
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    world: World,
) -> AsyncIterator[Api]:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    wa = FakeWhatsAppClient()
    app.state.wa = wa
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Api(client, wa, get_settings(), world)


async def open_ticket(
    sessions: async_sessionmaker[AsyncSession],
    hospital_id: uuid.UUID | None,
    phone: str = PHONE_A,
    channel: str = CHANNEL_ID,
) -> uuid.UUID:
    return await HandoffService(sessions).open_ticket(
        hospital_id=hospital_id,
        patient_id=None,
        thread_id=f"{channel}:{phone}",
        reason="patient asked for a human",
    )


# --------------------------------------------------------------------------- auth


async def test_missing_bad_and_expired_tokens_are_401(api: Api) -> None:
    assert (await api.client.get("/admin/handoffs")).status_code == 401
    wrong = jwt.encode(
        {"sub": "x", "role": "helpdesk", "hospital_ids": [], "exp": 9999999999},
        "another-secret-another-secret-another-secret",
        algorithm="HS256",
    )
    for headers in (
        {"Authorization": f"Bearer {wrong}"},
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": f"Basic {wrong}"},
        api.token(ttl_s=-120),  # expired beyond the leeway
        api.token(role="janitor"),
        api.token(hospitals=["not-a-uuid"]),  # type: ignore[list-item]
    ):
        r = await api.client.get("/admin/handoffs", headers=headers)
        assert r.status_code == 401, headers
        assert r.headers.get("www-authenticate") == "Bearer"
    # alg=none and a token without exp are refused too.
    none_tok = jwt.encode({"sub": "x", "role": "superadmin"}, None, algorithm="none")
    assert (
        await api.client.get("/admin/handoffs", headers={"Authorization": f"Bearer {none_tok}"})
    ).status_code == 401
    no_exp = jwt.encode({"sub": "x", "role": "superadmin"}, SECRET, algorithm="HS256")
    assert (
        await api.client.get("/admin/handoffs", headers={"Authorization": f"Bearer {no_exp}"})
    ).status_code == 401


async def test_wrong_hospital_is_403(api: Api, sessions: async_sessionmaker[AsyncSession]) -> None:
    ticket = await open_ticket(sessions, api.world.hospital_id)
    other = api.token(hospitals=[api.world.other_hospital_id])
    r = await api.client.get(
        "/admin/handoffs", params={"hospital_id": str(api.world.hospital_id)}, headers=other
    )
    assert r.status_code == 403
    r = await api.client.post(f"/admin/handoffs/{ticket}/reply", json={"text": "hi"}, headers=other)
    assert r.status_code == 403
    assert api.wa.sent == []
    r = await api.client.post(
        f"/admin/hospitals/{api.world.hospital_id}/documents",
        files={"file": ("faq.md", b"OPD 9 to 5", "text/markdown")},
        headers=api.token(Role.HOSPITAL_ADMIN, hospitals=[api.world.other_hospital_id]),
    )
    assert r.status_code == 403
    # Right hospital, wrong role: helpdesk cannot upload documents.
    r = await api.client.post(
        f"/admin/hospitals/{api.world.hospital_id}/documents",
        files={"file": ("faq.md", b"OPD 9 to 5", "text/markdown")},
        headers=api.token(Role.HELPDESK),
    )
    assert r.status_code == 403


# --------------------------------------------------------------------------- list


async def test_list_shows_open_tickets_of_my_hospitals_only(
    api: Api, sessions: async_sessionmaker[AsyncSession]
) -> None:
    mine = await open_ticket(sessions, api.world.hospital_id)
    await open_ticket(sessions, api.world.other_hospital_id, phone=PHONE_B)
    network = await open_ticket(sessions, None, phone=PHONE_B, channel="100000000000999")
    closed = await open_ticket(sessions, api.world.hospital_id, phone=PHONE_B)
    async with sessions() as s:
        row = await s.get(HandoffTicket, closed)
        assert row is not None
        row.status = HandoffStatus.CLOSED
        await s.commit()

    r = await api.client.get("/admin/handoffs", headers=api.token())
    assert r.status_code == 200
    assert [t["id"] for t in r.json()] == [str(mine)]
    assert r.json()[0]["reason"] == "patient asked for a human"
    assert r.json()[0]["bot_paused_for_s"] == 0

    r = await api.client.get("/admin/handoffs", headers=api.token(Role.SUPERADMIN, hospitals=[]))
    assert {t["id"] for t in r.json()} >= {str(mine), str(network)}
    assert str(closed) not in {t["id"] for t in r.json()}

    r = await api.client.get(
        "/admin/handoffs", params={"status": "CLOSED"}, headers=api.token(Role.HOSPITAL_ADMIN)
    )
    assert [t["id"] for t in r.json()] == [str(closed)]


# --------------------------------------------------------------------------- reply + pause


async def test_reply_reaches_patient_and_pauses_bot_for_30_minutes(
    api: Api, sessions: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    ticket = await open_ticket(sessions, api.world.hospital_id)
    r = await api.client.post(
        f"/admin/handoffs/{ticket}/reply",
        json={"text": "Hi, this is Meera from the Lotus helpdesk."},
        headers=api.token(),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "IN_PROGRESS"
    assert body["bot_paused_for_s"] == 1800

    assert [(m.channel_id, m.to, m.kind, m.body) for m in api.wa.sent] == [
        (CHANNEL_ID, PHONE_A, "text", "Hi, this is Meera from the Lotus helpdesk.")
    ]
    ttl = await redis_client.ttl(pause_key(f"{CHANNEL_ID}:{PHONE_A}"))
    assert 1790 <= ttl <= 1800

    async with sessions() as s:
        audit = (
            await s.scalars(select(AuditLog).where(AuditLog.action == "handoff.replied"))
        ).one()
        logged = (
            await s.scalars(select(MessageLog).where(MessageLog.direction == "outbound"))
        ).one()
    assert audit.actor == "admin:staff-1" and audit.entity_id == str(ticket)
    assert "Meera" not in str(audit.payload)  # message text lives in message_log only
    assert logged.phone == PHONE_A and logged.body == {
        "text": "Hi, this is Meera from the Lotus helpdesk."
    }

    listed = (await api.client.get("/admin/handoffs", headers=api.token())).json()
    assert 1790 <= listed[0]["bot_paused_for_s"] <= 1800

    # Closing with a final reply; replying to a closed ticket is a conflict.
    r = await api.client.post(
        f"/admin/handoffs/{ticket}/reply", json={"text": "Bye", "close": True}, headers=api.token()
    )
    assert r.json()["status"] == "CLOSED"
    r = await api.client.post(
        f"/admin/handoffs/{ticket}/reply", json={"text": "again"}, headers=api.token()
    )
    assert r.status_code == 409


async def test_reply_errors(api: Api, sessions: async_sessionmaker[AsyncSession]) -> None:
    r = await api.client.post(
        f"/admin/handoffs/{uuid.uuid4()}/reply", json={"text": "hi"}, headers=api.token()
    )
    assert r.status_code == 404
    ticket = await open_ticket(sessions, api.world.hospital_id)
    r = await api.client.post(
        f"/admin/handoffs/{ticket}/reply", json={"text": ""}, headers=api.token()
    )
    assert r.status_code == 422
    # Network-level ticket (no hospital): only a superadmin may answer it.
    network = await open_ticket(sessions, None, channel="100000000000999")
    r = await api.client.post(
        f"/admin/handoffs/{network}/reply", json={"text": "hi"}, headers=api.token()
    )
    assert r.status_code == 403
    r = await api.client.post(
        f"/admin/handoffs/{network}/reply",
        json={"text": "hi"},
        headers=api.token(Role.SUPERADMIN, hospitals=[]),
    )
    assert r.status_code == 200


async def test_failed_delivery_lifts_the_pause(
    api: Api, sessions: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    async def fail(*_: Any) -> None:
        raise RuntimeError("graph api down")

    api.wa.send_text = fail  # type: ignore[method-assign]
    ticket = await open_ticket(sessions, api.world.hospital_id)
    r = await api.client.post(
        f"/admin/handoffs/{ticket}/reply", json={"text": "hi"}, headers=api.token()
    )
    assert r.status_code == 502
    assert not await redis_client.exists(pause_key(f"{CHANNEL_ID}:{PHONE_A}"))
    async with sessions() as s:
        row = await s.get(HandoffTicket, ticket)
    assert row is not None and row.status == HandoffStatus.OPEN


# --------------------------------------------------------------------------- documents


async def test_upload_document_then_reupload_replaces(
    api: Api, sessions: async_sessionmaker[AsyncSession]
) -> None:
    url = f"/admin/hospitals/{api.world.hospital_id}/documents"
    admin = api.token(Role.HOSPITAL_ADMIN)
    html = b"<html><body><h1>OPD</h1><p>OPD timings: 9 AM to 5 PM.</p><script>x()</script></body>"
    r = await api.client.post(
        url, files={"file": ("opd-timings.html", html, "text/html")}, headers=admin
    )
    assert r.status_code == 201, r.text
    assert r.json() == {"title": "opd-timings", "chunks": 1, "replaced_chunks": 0}

    r = await api.client.post(
        url,
        data={"title": "opd-timings"},
        files={"file": ("new.md", b"# OPD\nNow 8 AM to 6 PM.", "text/markdown")},
        headers=admin,
    )
    assert r.json() == {"title": "opd-timings", "chunks": 1, "replaced_chunks": 1}
    async with sessions() as s:
        rows = list(await s.scalars(select(DocChunk)))
        audit = list(
            await s.scalars(select(AuditLog).where(AuditLog.action == "document.uploaded"))
        )
    assert [c.content for c in rows] == ["OPD Now 8 AM to 6 PM."]
    assert rows[0].hospital_id == api.world.hospital_id
    assert len(audit) == 2

    listed = await api.client.get(url, headers=admin)
    assert listed.json() == [{"title": "opd-timings", "chunks": 1, "replaced_chunks": 0}]


async def test_upload_validation(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = api.token(Role.SUPERADMIN, hospitals=[])
    url = f"/admin/hospitals/{api.world.hospital_id}/documents"
    r = await api.client.post(
        url, files={"file": ("faq.docx", b"PK..", "application/octet-stream")}, headers=admin
    )
    assert r.status_code == 422
    r = await api.client.post(
        url, files={"file": ("empty.md", b"   ", "text/markdown")}, headers=admin
    )
    assert r.status_code == 422
    r = await api.client.post(
        f"/admin/hospitals/{uuid.uuid4()}/documents",
        files={"file": ("faq.md", b"OPD", "text/markdown")},
        headers=admin,
    )
    assert r.status_code == 404
    monkeypatch.setattr(api.settings, "rag_max_upload_bytes", 1024)
    r = await api.client.post(
        url, files={"file": ("big.md", b"a " * 2000, "text/markdown")}, headers=admin
    )
    assert r.status_code == 413
