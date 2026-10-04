"""
ClawMux — control-plane authentication helpers.

Shared by every endpoint guarded by a static secret (X-Api-Token, the Mattermost action
secret, the Bitrix24 webhook token):
  - bytes-safe constant-time comparison (a non-ASCII value must be a 401, not a 500);
  - per-client throttling of failed attempts, so a secret cannot be brute-forced.

The client key is the socket peer address. Behind a reverse proxy run uvicorn with
--proxy-headers and --forwarded-allow-ips so it reflects the real client, otherwise all
callers share the proxy's address and one attacker can lock everyone out.
"""

import secrets
import time
from collections import deque
from collections.abc import Callable

import structlog
from fastapi import Header, HTTPException, Request, status

from src.core.config import settings

logger = structlog.get_logger(__name__)


def secrets_match(provided: str, expected: str) -> bool:
    """Constant-time equality that is False for an unset secret and safe for non-ASCII input."""
    return bool(expected) and secrets.compare_digest(provided.encode(), expected.encode())


class AuthFailureLimiter:
    """Sliding-window counter of failed authentication attempts per client key."""

    def __init__(
        self,
        max_failures: int,
        window_sec: float,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.max_keys = max_keys
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, key: str) -> deque[float]:
        attempts = self._failures.get(key)
        if attempts is None:
            return deque()
        cutoff = self._clock() - self.window_sec
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if not attempts:
            del self._failures[key]
        return attempts

    def is_blocked(self, key: str) -> bool:
        return len(self._recent(key)) >= self.max_failures

    def retry_after(self, key: str) -> int:
        attempts = self._recent(key)
        if not attempts:
            return 0
        return max(1, int(attempts[0] + self.window_sec - self._clock()) + 1)

    def record_failure(self, key: str) -> None:
        if key not in self._failures and len(self._failures) >= self.max_keys:
            self._failures.pop(next(iter(self._failures)))
        self._failures.setdefault(key, deque()).append(self._clock())


limiter = AuthFailureLimiter(settings.auth_max_failures, settings.auth_failure_window_sec)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def ensure_not_throttled(request: Request) -> None:
    key = _client_key(request)
    if limiter.is_blocked(key):
        logger.warning("auth_throttled", client=key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed authentication attempts",
            headers={"Retry-After": str(limiter.retry_after(key))},
        )


def reject_credentials(request: Request, detail: str) -> HTTPException:
    """Record a failed attempt and build the 401 to raise."""
    limiter.record_failure(_client_key(request))
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def verify_shared_secret(request: Request, provided: str, expected: str, *, detail: str) -> None:
    """Throttle-aware check of a static secret; raises 429 / 401."""
    ensure_not_throttled(request)
    if not secrets_match(provided, expected):
        raise reject_credentials(request, detail)


async def require_api_token(request: Request, x_api_token: str = Header("", alias="x-api-token")) -> None:
    """FastAPI dependency guarding the control-plane endpoints."""
    verify_shared_secret(request, x_api_token, settings.api_token, detail="Invalid or missing API token")
