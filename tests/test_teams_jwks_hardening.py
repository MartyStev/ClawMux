"""Unauthenticated Teams callers must not be able to stall the loop or force JWKS refetches."""

import asyncio
import threading
import time
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClientError

from src.api import teams as teams_api
from src.core.config import settings
from src.services import teams_auth

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "teams_app_id", "bot-app-id")
    monkeypatch.setattr(settings, "teams_jwt_audience", "")
    monkeypatch.setattr(settings, "teams_jwks_urls", "https://jwks.test/keys")
    monkeypatch.setattr(teams_auth, "_jwk_clients", {})
    monkeypatch.setattr(teams_auth, "_jwks_cooldown_until", {})
    monkeypatch.setattr(teams_auth, "_known_kids", {})


def _token(kid: str) -> str:
    return jwt.encode(
        {"aud": "bot-app-id", "iss": "https://api.botframework.com", "exp": int(time.time()) + 3600},
        KEY,
        algorithm="RS256",
        headers={"kid": kid},
    )


class _Client:
    """Knows only `good_kid`; any other kid costs one 'network' lookup and fails."""

    def __init__(self, good_kid: str = "good"):
        self.good_kid = good_kid
        self.lookups = 0

    def get_signing_key_from_jwt(self, token):
        self.lookups += 1
        if jwt.get_unverified_header(token)["kid"] != self.good_kid:
            raise PyJWKClientError("kid not found")
        holder = MagicMock()
        holder.key = KEY.public_key()
        return holder


def _verify(token: str) -> None:
    teams_auth.verify_inbound_token(f"Bearer {token}")


def test_random_kids_trigger_a_single_jwks_lookup_during_cooldown(monkeypatch):
    client = _Client()
    monkeypatch.setattr(teams_auth, "_get_jwk_client", lambda url: client)

    for i in range(10):
        with pytest.raises(teams_auth.TeamsAuthError):
            _verify(_token(f"random-{i}"))

    assert client.lookups == 1


def test_known_kid_still_verifies_during_cooldown(monkeypatch):
    client = _Client()
    monkeypatch.setattr(teams_auth, "_get_jwk_client", lambda url: client)

    _verify(_token("good"))  # learns the kid
    with pytest.raises(teams_auth.TeamsAuthError):
        _verify(_token("attacker-1"))  # starts the cooldown
    _verify(_token("good"))  # must not be locked out


def test_lookup_allowed_again_after_cooldown(monkeypatch):
    client = _Client()
    monkeypatch.setattr(teams_auth, "_get_jwk_client", lambda url: client)

    with pytest.raises(teams_auth.TeamsAuthError):
        _verify(_token("rotated"))
    monkeypatch.setitem(teams_auth._jwks_cooldown_until, "https://jwks.test/keys", 0.0)
    client.good_kid = "rotated"

    _verify(_token("rotated"))


def test_jwks_client_uses_short_timeout(monkeypatch):
    captured = {}

    class _Fake:
        def __init__(self, url, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(teams_auth, "PyJWKClient", _Fake)
    teams_auth._get_jwk_client("https://jwks.test/other")

    assert captured["timeout"] <= 10


def test_webhook_verifies_token_off_the_event_loop(monkeypatch):
    seen: dict[str, threading.Thread] = {}

    def fake_verify(authorization):  # noqa: ARG001
        seen["thread"] = threading.current_thread()

    monkeypatch.setattr(teams_api, "verify_inbound_token", fake_verify)
    request = MagicMock()
    request.headers = {"authorization": "Bearer x"}

    async def _json():
        return {"type": "ping"}

    request.json = _json

    asyncio.run(teams_api.teams_webhook_messages(request))

    assert seen["thread"] is not threading.main_thread()
