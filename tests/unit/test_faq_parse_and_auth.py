"""Phase 8 unit checks: FAQ answer parsing and admin JWT decoding."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app.admin.auth import AdminPrincipal, Role, decode_token, issue_token
from app.config import Settings
from app.rag.answer import NO_ANSWER, parse_answer
from app.rag.retrieve import RetrievedChunk

CHUNKS = [
    RetrievedChunk(uuid.uuid4(), "OPD Timings", "OPD 9 to 5", 0.8),
    RetrievedChunk(uuid.uuid4(), "OPD Timings", "Closed Sundays", 0.7),
    RetrievedChunk(uuid.uuid4(), "Parking", "Basement", 0.4),
]


def test_parse_answer_variants() -> None:
    ok = parse_answer('```json\n{"answer": "9 to 5", "sources": ["Parking", "Nope"]}\n```', CHUNKS)
    assert ok.found and ok.answer == "9 to 5" and ok.sources == ["Parking"]
    plain = parse_answer("OPD is 9 to 5.", CHUNKS)
    assert plain.found and plain.sources == ["OPD Timings", "Parking"]
    assert not parse_answer(NO_ANSWER, CHUNKS).found
    assert not parse_answer('{"answer": "NO_ANSWER", "sources": []}', CHUNKS).found
    assert not parse_answer('{"answer": ""}', CHUNKS).found
    assert not parse_answer("   ", CHUNKS).found
    assert len(parse_answer("x" * 5000, CHUNKS).answer) == 1200


SETTINGS = Settings(env="test", jwt_secret="unit-secret-unit-secret-unit-secret-1234")  # type: ignore[arg-type]


def test_decode_token_roundtrip_and_scope() -> None:
    h1, h2 = uuid.uuid4(), uuid.uuid4()
    p = decode_token(
        issue_token(SETTINGS, sub="u1", role=Role.HELPDESK, hospital_ids=[h1]), SETTINGS
    )
    assert p == AdminPrincipal("u1", Role.HELPDESK, frozenset({h1}))
    assert p.can_access(h1) and not p.can_access(h2) and not p.can_access(None)
    with pytest.raises(HTTPException) as exc:
        p.require_hospital(h2)
    assert exc.value.status_code == 403
    root = AdminPrincipal("r", Role.SUPERADMIN, frozenset())
    assert root.can_access(h2) and root.can_access(None)


@pytest.mark.parametrize(
    "extra",
    [
        {"hospital_ids": "not-a-list"},
        {"sub": "  "},
    ],
)
def test_decode_token_rejects_bad_claims(extra: dict[str, object]) -> None:
    import jwt

    claims = {"sub": "u1", "role": "helpdesk", "hospital_ids": [], "exp": 9999999999, **extra}
    token = jwt.encode(claims, SETTINGS.jwt_secret.get_secret_value(), algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        decode_token(token, SETTINGS)
    assert exc.value.status_code == 401
