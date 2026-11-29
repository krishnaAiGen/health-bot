"""App-level symmetric encryption (Fernet) for secrets at rest, e.g. `hospitals.adapter_config`.

`ENCRYPTION_KEY` holds one or more urlsafe-base64 Fernet keys separated by commas. The first key
encrypts; every key is tried on decrypt, so keys can be rotated without a flag day
(MultiFernet). Generate a key with `generate_key()`."""

from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from pydantic import SecretStr

from app.config import get_settings


class CryptoError(Exception):
    """Base class for encryption problems."""


class EncryptionKeyMissing(CryptoError):
    """ENCRYPTION_KEY is not set but something needs to encrypt or decrypt."""

    def __init__(self) -> None:
        super().__init__(
            "ENCRYPTION_KEY is not set. Generate one with "
            "`uv run python -c 'from app.crypto import generate_key; print(generate_key())'` "
            "and put it in .env."
        )


class InvalidEncryptionKey(CryptoError):
    """ENCRYPTION_KEY is set but is not a valid Fernet key."""


class DecryptionFailed(CryptoError):
    """The ciphertext was not produced by any configured key, or was tampered with."""


def generate_key() -> str:
    return Fernet.generate_key().decode("ascii")


def _keyring(key: SecretStr | str | None) -> MultiFernet:
    if key is None:
        key = get_settings().encryption_key
    raw = key.get_secret_value() if isinstance(key, SecretStr) else key
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise EncryptionKeyMissing()
    try:
        return MultiFernet([Fernet(p.encode("ascii")) for p in parts])
    except (ValueError, UnicodeEncodeError) as exc:
        # Never echo the key material.
        raise InvalidEncryptionKey(
            "ENCRYPTION_KEY must be 32 url-safe base64-encoded bytes (comma-separated for rotation)"
        ) from exc


def encrypt(data: bytes, *, key: SecretStr | str | None = None) -> bytes:
    return _keyring(key).encrypt(data)


def decrypt(token: bytes, *, key: SecretStr | str | None = None) -> bytes:
    try:
        return _keyring(key).decrypt(token)
    except InvalidToken as exc:
        raise DecryptionFailed("ciphertext could not be decrypted with ENCRYPTION_KEY") from exc


def encrypt_json(value: Any, *, key: SecretStr | str | None = None) -> bytes:
    return encrypt(json.dumps(value, separators=(",", ":")).encode("utf-8"), key=key)


def decrypt_json(token: bytes, *, key: SecretStr | str | None = None) -> Any:
    plain = decrypt(token, key=key)
    try:
        return json.loads(plain)
    except ValueError as exc:
        raise DecryptionFailed("decrypted payload is not JSON") from exc
