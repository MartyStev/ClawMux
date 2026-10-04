"""
ClawMux — validation of OpenClaw instance URLs.

The instance URL receives our device/gateway tokens over WebSocket, so it is checked both
when the provisioning webhook returns it and again right before every connect (a DB row
may have been edited since).
"""

from urllib.parse import urlparse

from src.core.config import settings


class InstanceTargetError(ValueError):
    """Raised when an instance URL must not receive our credentials."""


def validate_instance_url(instance_url: str) -> None:
    parsed = urlparse(instance_url)
    if parsed.scheme not in ("ws", "wss"):
        raise InstanceTargetError(f"Instance URL scheme not allowed: {parsed.scheme!r} (expected ws/wss)")
    if not parsed.hostname:
        raise InstanceTargetError("Instance URL has no host component")

    allowed = {h.strip().lower() for h in settings.provisioning_allowed_instance_hosts.split(",") if h.strip()}
    if not allowed:
        if settings.strict_security:
            raise InstanceTargetError("PROVISIONING_ALLOWED_INSTANCE_HOSTS must be set when STRICT_SECURITY is on")
        return
    if parsed.hostname.lower() not in allowed:
        raise InstanceTargetError(
            f"Instance URL host {parsed.hostname!r} is not in the PROVISIONING_ALLOWED_INSTANCE_HOSTS allowlist"
        )
