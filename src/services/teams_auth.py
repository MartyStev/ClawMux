"""
ClawMux — Microsoft Teams inbound request verification.

Two defenses for POST /api/v1/teams/messages:
  1. verify_inbound_token() — validates the Bot Framework Bearer JWT
     (signature via Microsoft JWKS, audience, issuer, expiry).
  2. is_allowed_service_url() — whitelists activity serviceUrl hosts so the
     adapter's OAuth token is never sent to an attacker-controlled URL (SSRF).
"""

import ipaddress
import time
from urllib.parse import urlparse

import jwt
import structlog
from jwt import PyJWKClient, PyJWKClientError

from src.core.config import settings

logger = structlog.get_logger(__name__)


class TeamsAuthError(Exception):
    """Raised when an inbound Teams request fails verification."""


_jwk_clients: dict[str, PyJWKClient] = {}

# PyJWKClient refetches the JWKS whenever a token carries an unknown `kid`, and the
# endpoint is unauthenticated, so junk tokens with random kids could force a network
# call per request. After a failed lookup, only kids that already verified once are
# accepted until the cooldown ends.
_JWKS_FETCH_TIMEOUT_SEC = 5
_JWKS_FAILURE_COOLDOWN_SEC = 30.0
_jwks_cooldown_until: dict[str, float] = {}
_known_kids: dict[str, set[str]] = {}


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _get_jwk_client(url: str) -> PyJWKClient:
    if url not in _jwk_clients:
        _jwk_clients[url] = PyJWKClient(url, lifespan=86400, timeout=_JWKS_FETCH_TIMEOUT_SEC)
    return _jwk_clients[url]


def _signing_key(jwks_url: str, token: str):
    kid = str(jwt.get_unverified_header(token).get("kid") or "")
    now = time.monotonic()
    if now < _jwks_cooldown_until.get(jwks_url, 0.0) and kid not in _known_kids.get(jwks_url, set()):
        raise PyJWKClientError("JWKS lookup for unknown kid is on cooldown")
    try:
        key = _get_jwk_client(jwks_url).get_signing_key_from_jwt(token)
    except PyJWKClientError:
        _jwks_cooldown_until[jwks_url] = now + _JWKS_FAILURE_COOLDOWN_SEC
        raise
    _known_kids.setdefault(jwks_url, set()).add(kid)
    return key


def verify_inbound_token(authorization: str | None) -> None:
    """
    Verify the `Authorization: Bearer <jwt>` header of an inbound activity.

    Raises TeamsAuthError on any failure (missing header, bad signature,
    wrong audience/issuer, expired token).
    """
    audience = settings.teams_jwt_audience.strip() or settings.teams_app_id.strip()
    if not audience:
        raise TeamsAuthError("Teams inbound verification disabled: TEAMS_APP_ID/TEAMS_JWT_AUDIENCE not configured")

    if not authorization or not authorization.startswith("Bearer "):
        raise TeamsAuthError("Missing Bearer token")
    token = authorization[len("Bearer ") :].strip()
    if not token:
        raise TeamsAuthError("Empty Bearer token")

    issuers = _split_csv(settings.teams_allowed_issuers)
    jwks_urls = _split_csv(settings.teams_jwks_urls)

    last_error: Exception | None = None
    for jwks_url in jwks_urls:
        try:
            signing_key = _signing_key(jwks_url, token)
            jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=audience,
                issuer=issuers,
                options={"require": ["exp", "iss", "aud"]},
            )
            return
        except jwt.PyJWTError as e:
            last_error = e
        except Exception as e:
            # JWKS endpoint unreachable / malformed — try the next URL
            last_error = e

    raise TeamsAuthError(f"Token verification failed: {last_error}")


def _https_hostname(url: str) -> str:
    """Lower-cased hostname of an HTTPS URL, or "" for anything else (incl. IP literals)."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    if parsed.scheme != "https" or not host:
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return ""


def _host_matches(host: str, allowed_csv: str) -> bool:
    return any(host == a or host.endswith("." + a) for a in (h.lower() for h in _split_csv(allowed_csv)))


def is_allowed_service_url(service_url: str) -> bool:
    """
    True if the serviceUrl is HTTPS and its host matches the configured
    whitelist (exact host or subdomain of a whitelisted entry).
    """
    host = _https_hostname(service_url)
    return bool(host) and _host_matches(host, settings.teams_allowed_service_url_hosts)


def is_allowed_download_url(url: str) -> bool:
    """
    True if an attachment downloadUrl / FileConsent uploadUrl is HTTPS, not an
    IP literal, and on the download whitelist or a whitelisted serviceUrl host.
    These URLs can be chosen by the remote party (e.g. Direct Line), so they
    must never be fetched or written to blindly.
    """
    host = _https_hostname(url)
    if not host:
        return False
    return _host_matches(host, settings.teams_allowed_download_hosts) or _host_matches(
        host, settings.teams_allowed_service_url_hosts
    )
