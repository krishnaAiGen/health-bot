"""Twilio webhook signature (`X-Twilio-Signature`).

signature = base64(HMAC-SHA1(auth_token, url + concat(name + value for params sorted by
name))), where `url` is the exact public URL Twilio requested (configured as
TWILIO_WEBHOOK_URL, since behind ngrok / a proxy `request.url` is not what Twilio signed).
Same algorithm as twilio-python's RequestValidator for form-encoded POSTs."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Iterable

TWILIO_SIGNATURE_HEADER = "X-Twilio-Signature"


def twilio_signature(url: str, params: Iterable[tuple[str, str]], auth_token: str) -> str:
    data = url
    # Sorted by name; repeated names keep every value, values sorted too (RequestValidator).
    for name, value in sorted(params):
        data += name + value
    digest = hmac.new(auth_token.encode(), data.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def verify_twilio_signature(
    url: str, params: Iterable[tuple[str, str]], header: str | None, auth_token: str
) -> bool:
    """Constant-time check; fails closed without a token, URL or header."""
    if not auth_token or not url or not header:
        return False
    expected = twilio_signature(url, params, auth_token).encode()
    return hmac.compare_digest(expected, header.strip().encode("utf-8", "replace"))
