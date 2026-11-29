"""Meta webhook signature check (PRD 9.1): `X-Hub-Signature-256: sha256=<hex>` is the
HMAC-SHA256 of the raw request body keyed with the app secret."""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_HEADER = "X-Hub-Signature-256"
_PREFIX = "sha256="


def sign(body: bytes, secret: str) -> str:
    """Header value Meta would send for `body` (used by tests and local replay tools)."""
    return _PREFIX + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, header: str | None, secret: str) -> bool:
    """Constant-time check. Fails closed: no secret configured or no header -> False."""
    header = (header or "").strip()
    if not secret or not header.startswith(_PREFIX):
        return False
    expected = sign(body, secret).encode()
    # bytes, not str: compare_digest rejects non-ASCII str, and a hostile header may hold it.
    return hmac.compare_digest(expected, header.lower().encode("utf-8", "replace"))
