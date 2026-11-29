"""app/crypto.py: Fernet helpers for `hospitals.adapter_config` (PRD 8.1, 10)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app import crypto
from app.config import get_settings


def test_json_round_trip_and_ciphertext_hides_plaintext() -> None:
    key = crypto.generate_key()
    cfg = {"base_url": "https://fhir.example", "auth": {"type": "bearer", "token": "s3cret"}}
    token = crypto.encrypt_json(cfg, key=key)
    assert isinstance(token, bytes)
    assert b"s3cret" not in token and b"fhir.example" not in token
    assert crypto.decrypt_json(token, key=key) == cfg
    assert crypto.decrypt_json(token, key=SecretStr(key)) == cfg


def test_missing_key_is_a_clear_error() -> None:
    with pytest.raises(crypto.EncryptionKeyMissing, match="ENCRYPTION_KEY is not set"):
        crypto.encrypt(b"x", key="")
    with pytest.raises(crypto.EncryptionKeyMissing):
        crypto.decrypt(b"x", key=SecretStr(" , "))


def test_invalid_key_does_not_echo_key_material() -> None:
    with pytest.raises(crypto.InvalidEncryptionKey) as info:
        crypto.encrypt(b"x", key="not-a-fernet-key")
    assert "not-a-fernet-key" not in str(info.value)


def test_wrong_key_or_tampering_fails() -> None:
    token = crypto.encrypt(b"hello", key=crypto.generate_key())
    with pytest.raises(crypto.DecryptionFailed):
        crypto.decrypt(token, key=crypto.generate_key())
    key = crypto.generate_key()
    good = bytearray(crypto.encrypt(b"hello", key=key))
    good[-5] ^= 0x01
    with pytest.raises(crypto.DecryptionFailed):
        crypto.decrypt(bytes(good), key=key)


def test_non_json_payload_is_decryption_failure() -> None:
    key = crypto.generate_key()
    with pytest.raises(crypto.DecryptionFailed, match="not JSON"):
        crypto.decrypt_json(crypto.encrypt(b"\xff not json", key=key), key=key)


def test_key_rotation_new_key_first_old_still_decrypts() -> None:
    old, new = crypto.generate_key(), crypto.generate_key()
    legacy = crypto.encrypt_json({"v": 1}, key=old)
    rotated = f"{new},{old}"
    assert crypto.decrypt_json(legacy, key=rotated) == {"v": 1}
    fresh = crypto.encrypt_json({"v": 2}, key=rotated)
    assert crypto.decrypt_json(fresh, key=new) == {"v": 2}  # encrypts with the first key


def test_defaults_to_settings_key(monkeypatch: pytest.MonkeyPatch) -> None:
    key = crypto.generate_key()
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENCRYPTION_KEY", key)
    get_settings.cache_clear()
    try:
        token = crypto.encrypt_json({"a": 1})
        assert crypto.decrypt_json(token, key=key) == {"a": 1}
        monkeypatch.setenv("ENCRYPTION_KEY", "")
        get_settings.cache_clear()
        with pytest.raises(crypto.EncryptionKeyMissing):
            crypto.decrypt_json(token)
    finally:
        get_settings.cache_clear()
