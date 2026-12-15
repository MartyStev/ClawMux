"""Startup security checks: warnings by default, hard failure under STRICT_SECURITY."""

import pytest
from cryptography.fernet import Fernet

from src.core.config import settings
from src.core.security import SecurityConfigError, enforce_security_settings, security_problems


@pytest.fixture()
def secure(monkeypatch):
    """A fully hardened configuration; each test weakens one thing."""
    for name, value in {
        "credential_encryption_key": "",
        "credential_encryption_keys": Fernet.generate_key().decode(),
        "credential_allow_plaintext": False,
        "api_token": "a" * 40,
        "mm_action_shared_secret": "m" * 24,
        "bitrix_inbound_secret": "b" * 24,
        "enable_auto_provisioning": True,
        "provisioning_allowlist": "telegram:*",
        "provisioning_allowed_instance_hosts": "openclaw-gw",
        "attachment_file_mode": "664",
        "strict_security": False,
    }.items():
        monkeypatch.setattr(settings, name, value)


def test_hardened_configuration_has_no_problems(secure):
    assert security_problems() == []


@pytest.mark.parametrize(
    "name,value,fragment",
    [
        ("credential_encryption_keys", "", "encryption key"),
        ("credential_allow_plaintext", True, "plaintext"),
        ("api_token", "short", "API_TOKEN"),
        ("mm_action_shared_secret", "short", "MM_ACTION_SHARED_SECRET"),
        ("bitrix_inbound_secret", "short", "BITRIX_INBOUND_SECRET"),
        ("provisioning_allowlist", "", "PROVISIONING_ALLOWLIST"),
        ("provisioning_allowed_instance_hosts", "", "PROVISIONING_ALLOWED_INSTANCE_HOSTS"),
    ],
)
def test_each_weakness_is_reported(secure, monkeypatch, name, value, fragment):
    monkeypatch.setattr(settings, name, value)
    assert any(fragment in p for p in security_problems())


def test_unset_secrets_are_not_weak_just_disabled(secure, monkeypatch):
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "bitrix_inbound_secret", "")
    assert security_problems() == []


def test_provisioning_rules_only_matter_when_provisioning_is_enabled(secure, monkeypatch):
    monkeypatch.setattr(settings, "enable_auto_provisioning", False)
    monkeypatch.setattr(settings, "provisioning_allowlist", "")
    assert security_problems() == []


def test_non_strict_only_warns(secure, monkeypatch):
    monkeypatch.setattr(settings, "api_token", "short")
    assert enforce_security_settings() != []  # returned, not raised


def test_strict_refuses_to_start_and_lists_every_problem(secure, monkeypatch):
    monkeypatch.setattr(settings, "strict_security", True)
    monkeypatch.setattr(settings, "api_token", "short")
    monkeypatch.setattr(settings, "credential_allow_plaintext", True)
    with pytest.raises(SecurityConfigError) as exc:
        enforce_security_settings()
    assert "API_TOKEN" in str(exc.value) and "plaintext" in str(exc.value)


def test_malformed_encryption_key_fails_even_when_not_strict(secure, monkeypatch):
    from src.core.crypto import CredentialEncryptionError

    monkeypatch.setattr(settings, "credential_encryption_keys", "not-a-key")
    with pytest.raises(CredentialEncryptionError):
        enforce_security_settings()
