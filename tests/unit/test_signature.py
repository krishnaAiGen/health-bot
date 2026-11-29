"""X-Hub-Signature-256 verification (PRD 9.1, PRD 12 unit layer)."""

from __future__ import annotations

import hashlib
import hmac

from app.channel.signature import sign, verify_signature

SECRET = "app-secret"
BODY = b'{"object":"whatsapp_business_account","entry":[]}'


def test_valid_signature_is_accepted() -> None:
    header = "sha256=" + hmac.new(SECRET.encode(), BODY, hashlib.sha256).hexdigest()
    assert sign(BODY, SECRET) == header
    assert verify_signature(BODY, header, SECRET)


def test_uppercase_hex_and_surrounding_space_are_accepted() -> None:
    header = sign(BODY, SECRET)
    assert verify_signature(BODY, "sha256=" + header[7:].upper(), SECRET)
    assert verify_signature(BODY, f" {header} ", SECRET)


def test_tampered_body_wrong_secret_and_bad_headers_are_rejected() -> None:
    header = sign(BODY, SECRET)
    assert not verify_signature(BODY + b" ", header, SECRET)
    assert not verify_signature(BODY, sign(BODY, "other-secret"), SECRET)
    assert not verify_signature(BODY, None, SECRET)
    assert not verify_signature(BODY, "", SECRET)
    assert not verify_signature(BODY, header[7:], SECRET)  # no "sha256=" prefix
    assert not verify_signature(BODY, "sha1=" + header[7:], SECRET)
    assert not verify_signature(BODY, "sha256=zz", SECRET)
    assert not verify_signature(BODY, "sha256=é" + header[8:], SECRET)  # non-ASCII, no crash


def test_missing_secret_fails_closed() -> None:
    """With WA_APP_SECRET unset nothing verifies, not even a body signed with ''."""
    assert not verify_signature(BODY, sign(BODY, ""), "")
