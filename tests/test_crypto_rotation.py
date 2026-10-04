"""Credential encryption: key rotation, fail-fast validation, strict/plaintext modes."""

import pytest
from cryptography.fernet import Fernet

from src.core.config import settings
from src.core.crypto import (
    CredentialEncryptionError,
    decrypt_secret,
    encrypt_secret,
    is_encrypted,
    needs_rotation,
    rotate_secret,
    validate_encryption_config,
)


def _key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(settings, "credential_encryption_key", "")
    monkeypatch.setattr(settings, "credential_encryption_keys", "")
    monkeypatch.setattr(settings, "credential_allow_plaintext", True)
    monkeypatch.setattr(settings, "strict_security", False)


def test_encrypts_with_newest_key_and_decrypts_with_any(monkeypatch):
    old, new = _key(), _key()
    monkeypatch.setattr(settings, "credential_encryption_keys", old)
    legacy_blob = encrypt_secret("gateway-token")

    monkeypatch.setattr(settings, "credential_encryption_keys", f"{new},{old}")
    assert decrypt_secret(legacy_blob) == "gateway-token"  # old key still accepted
    fresh_blob = encrypt_secret("gateway-token")

    monkeypatch.setattr(settings, "credential_encryption_keys", new)
    assert decrypt_secret(fresh_blob) == "gateway-token"  # written with the newest key
    with pytest.raises(CredentialEncryptionError):
        decrypt_secret(legacy_blob)  # old key retired


def test_rotate_secret_reencrypts_under_the_newest_key(monkeypatch):
    old, new = _key(), _key()
    monkeypatch.setattr(settings, "credential_encryption_keys", old)
    blob = encrypt_secret("device-token")

    monkeypatch.setattr(settings, "credential_encryption_keys", f"{new},{old}")
    rotated = rotate_secret(blob)
    assert rotated != blob and is_encrypted(rotated)

    monkeypatch.setattr(settings, "credential_encryption_keys", new)
    assert decrypt_secret(rotated) == "device-token"


def test_rotate_secret_encrypts_legacy_plaintext(monkeypatch):
    monkeypatch.setattr(settings, "credential_encryption_keys", _key())
    assert is_encrypted(rotate_secret("plain"))


def test_single_key_setting_still_works(monkeypatch):
    monkeypatch.setattr(settings, "credential_encryption_key", _key())
    assert decrypt_secret(encrypt_secret("x")) == "x"


def test_keys_setting_takes_precedence_over_single_key(monkeypatch):
    single, listed = _key(), _key()
    monkeypatch.setattr(settings, "credential_encryption_key", single)
    monkeypatch.setattr(settings, "credential_encryption_keys", listed)
    blob = encrypt_secret("x")

    monkeypatch.setattr(settings, "credential_encryption_key", "")
    assert decrypt_secret(blob) == "x"  # only the listed key is needed


def test_validate_rejects_a_malformed_key(monkeypatch):
    monkeypatch.setattr(settings, "credential_encryption_keys", f"{_key()},not-a-fernet-key")
    with pytest.raises(CredentialEncryptionError):
        validate_encryption_config()


def test_validate_is_a_noop_without_keys():
    validate_encryption_config()


def test_strict_mode_refuses_to_store_plaintext(monkeypatch):
    monkeypatch.setattr(settings, "strict_security", True)
    with pytest.raises(CredentialEncryptionError):
        encrypt_secret("secret")


def test_non_strict_without_key_stores_plaintext():
    assert encrypt_secret("secret") == "secret"


def test_plaintext_rejected_once_legacy_support_is_off(monkeypatch):
    monkeypatch.setattr(settings, "credential_encryption_keys", _key())
    monkeypatch.setattr(settings, "credential_allow_plaintext", False)
    with pytest.raises(CredentialEncryptionError):
        decrypt_secret("legacy-plaintext")


def test_needs_rotation_only_for_values_not_under_the_newest_key(monkeypatch):
    old, new = _key(), _key()
    monkeypatch.setattr(settings, "credential_encryption_keys", old)
    old_blob = encrypt_secret("v")

    monkeypatch.setattr(settings, "credential_encryption_keys", f"{new},{old}")
    assert needs_rotation(old_blob) is True
    assert needs_rotation("plaintext") is True
    assert needs_rotation(rotate_secret(old_blob)) is False
