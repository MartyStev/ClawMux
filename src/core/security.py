"""
ClawMux — startup security checks.

`security_problems()` lists weak or missing security settings. With STRICT_SECURITY=true the
router refuses to start while any exist; otherwise each is logged as a warning. Unset secrets
are not problems by themselves: the endpoint they guard is simply disabled.
"""

import structlog

from src.core.config import settings
from src.core.crypto import configured_keys, validate_encryption_config

logger = structlog.get_logger(__name__)

_MIN_API_TOKEN_CHARS = 32
_MIN_SHARED_SECRET_CHARS = 16


class SecurityConfigError(RuntimeError):
    """Raised at startup when STRICT_SECURITY is on and the configuration is weak."""


def security_problems() -> list[str]:
    problems: list[str] = []
    if not configured_keys():
        problems.append(
            "no credential encryption key (set CREDENTIAL_ENCRYPTION_KEYS): credentials stored in plaintext"
        )
    elif settings.credential_allow_plaintext:
        problems.append(
            "plaintext credentials are still accepted: run scripts/encrypt_existing_credentials.py, "
            "then set CREDENTIAL_ALLOW_PLAINTEXT=false"
        )

    for name, value, minimum in (
        ("API_TOKEN", settings.api_token, _MIN_API_TOKEN_CHARS),
        ("MM_ACTION_SHARED_SECRET", settings.mm_action_shared_secret, _MIN_SHARED_SECRET_CHARS),
        ("BITRIX_INBOUND_SECRET", settings.bitrix_inbound_secret, _MIN_SHARED_SECRET_CHARS),
    ):
        if value and len(value) < minimum:
            problems.append(f"{name} is shorter than {minimum} characters")

    if settings.enable_auto_provisioning and not settings.provisioning_allowlist.strip():
        problems.append("auto-provisioning is open to everyone: set PROVISIONING_ALLOWLIST")
    if not settings.provisioning_allowed_instance_hosts.strip():
        problems.append("PROVISIONING_ALLOWED_INSTANCE_HOSTS is empty: credentials may be sent to any ws/wss host")
    if settings.attachment_file_mode_bits & 0o002:
        problems.append("ATTACHMENT_FILE_MODE leaves downloaded files world-writable: use 664 (shared gid) or 644")
    return problems


def enforce_security_settings() -> list[str]:
    """Validate keys (always) and the rest of the security settings; raise under STRICT_SECURITY."""
    validate_encryption_config()  # a malformed key must fail now, not on the first credential read
    problems = security_problems()
    if problems and settings.strict_security:
        raise SecurityConfigError("STRICT_SECURITY is on but: " + "; ".join(problems))
    for problem in problems:
        logger.warning("security_setting_weak", problem=problem)
    return problems
