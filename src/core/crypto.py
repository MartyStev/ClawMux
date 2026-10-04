"""
ClawMux — Secret encryption at rest (Fernet).

OpenClaw device credentials (Ed25519 private key, device/gateway tokens) are
stored in PostgreSQL encrypted with CREDENTIAL_ENCRYPTION_KEY.

Stored format:   "fernet:v1:<base64 token>"
Legacy plaintext values (no prefix) are still readable, which allows a
zero-downtime rollout: set the key, then run
`scripts/encrypt_existing_credentials.py` to re-encrypt old rows.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator

from src.core.config import settings

PREFIX = "fernet:v1:"

_fernet: MultiFernet | None = None
_fernet_key_source: tuple[str, ...] | None = None


class CredentialEncryptionError(RuntimeError):
    """Raised when a value cannot be (de)crypted with the configured key."""


def configured_keys() -> tuple[str, ...]:
    """Fernet keys, newest first: CREDENTIAL_ENCRYPTION_KEYS, else the single legacy key."""
    listed = tuple(k.strip() for k in settings.credential_encryption_keys.split(",") if k.strip())
    if listed:
        return listed
    single = settings.credential_encryption_key.strip()
    return (single,) if single else ()


def _get_fernet() -> MultiFernet:
    global _fernet, _fernet_key_source
    keys = configured_keys()
    if not keys:
        raise CredentialEncryptionError(
            "No credential encryption key is configured but an encrypted credential was encountered"
        )
    if _fernet is None or _fernet_key_source != keys:
        try:
            _fernet = MultiFernet([Fernet(k.encode()) for k in keys])
        except (ValueError, TypeError) as e:
            raise CredentialEncryptionError(f"A credential encryption key is not a valid Fernet key: {e}") from e
        _fernet_key_source = keys
    return _fernet


def validate_encryption_config() -> None:
    """Fail fast at startup on a malformed key instead of on the first credential read."""
    if configured_keys():
        _get_fernet()


def is_encrypted(value: str) -> bool:
    return value.startswith(PREFIX)


def encrypt_secret(plaintext: str) -> str:
    """Encrypt with the newest key; plaintext passthrough when no key is set (refused in strict mode)."""
    if not configured_keys():
        if settings.strict_security:
            raise CredentialEncryptionError("STRICT_SECURITY is on but no credential encryption key is configured")
        return plaintext
    token = _get_fernet().encrypt(plaintext.encode()).decode()
    return f"{PREFIX}{token}"


def decrypt_secret(value: str) -> str:
    """Decrypt a 'fernet:v1:...' value; legacy plaintext passes through unless disallowed."""
    if not is_encrypted(value):
        if not settings.credential_allow_plaintext:
            raise CredentialEncryptionError(
                "Plaintext credential found but CREDENTIAL_ALLOW_PLAINTEXT is false; "
                "run scripts/encrypt_existing_credentials.py"
            )
        return value
    try:
        return _get_fernet().decrypt(value[len(PREFIX) :].encode()).decode()
    except InvalidToken as e:
        raise CredentialEncryptionError(
            "Failed to decrypt credential — none of the configured encryption keys matches the key "
            "the value was encrypted with"
        ) from e


def needs_rotation(value: str) -> bool:
    """True when *value* is plaintext or not decryptable by the newest key alone."""
    if not is_encrypted(value):
        return True
    keys = configured_keys()
    if not keys:
        raise CredentialEncryptionError("No credential encryption key is configured")
    try:
        Fernet(keys[0].encode()).decrypt(value[len(PREFIX) :].encode())
    except InvalidToken:
        return True
    return False


def rotate_secret(value: str) -> str:
    """Re-encrypt *value* under the newest key (encrypts legacy plaintext too)."""
    if not is_encrypted(value):
        return encrypt_secret(value)
    try:
        return f"{PREFIX}{_get_fernet().rotate(value[len(PREFIX) :].encode()).decode()}"
    except InvalidToken as e:
        raise CredentialEncryptionError("Cannot rotate credential: no configured key decrypts it") from e


class EncryptedText(TypeDecorator):
    """TEXT column transparently encrypted at rest via Fernet."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if is_encrypted(value):
            return value  # already encrypted (e.g. raw values from the script)
        return encrypt_secret(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_secret(value)
