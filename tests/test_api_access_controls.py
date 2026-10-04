"""Control-plane auth: bytes-safe compare, failure throttling, input validation, body size cap."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth import AuthFailureLimiter, secrets_match
from src.api.bitrix import router as bitrix_router
from src.api.body_limit import BodySizeLimitMiddleware
from src.api.mapping import router as mapping_router
from src.api.mm_action import router as mm_router
from src.api.notify import router as notify_router
from src.api.trigger import router as trigger_router
from src.core.config import settings

TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    import src.api.auth as auth

    monkeypatch.setattr(settings, "api_token", TOKEN)
    monkeypatch.setattr(settings, "mm_action_shared_secret", "mm-secret-value")
    monkeypatch.setattr(settings, "bitrix_inbound_secret", "bx-secret-value")
    monkeypatch.setattr(auth, "limiter", AuthFailureLimiter(max_failures=3, window_sec=60))


def _app(*routers, max_body: int | None = None) -> TestClient:
    app = FastAPI()
    for r in routers:
        app.include_router(r)
    if max_body is not None:
        app.add_middleware(BodySizeLimitMiddleware, max_bytes=max_body)
    return TestClient(app, raise_server_exceptions=False)


ALL = (trigger_router, notify_router, mapping_router, mm_router, bitrix_router)
GOOD = {"external_user_id": "u1", "text": "hi"}


# ── secrets_match / limiter ────────────────────────────────────────────────────


def test_secrets_match_handles_non_ascii_and_empty():
    assert secrets_match("abc", "abc")
    assert not secrets_match("abc", "abd")
    assert not secrets_match("пароль", "password")
    assert not secrets_match("anything", "")


def test_limiter_blocks_after_max_failures_and_recovers():
    now = [0.0]
    lim = AuthFailureLimiter(max_failures=2, window_sec=10, clock=lambda: now[0])
    for _ in range(2):
        assert not lim.is_blocked("1.2.3.4")
        lim.record_failure("1.2.3.4")
    assert lim.is_blocked("1.2.3.4")
    assert not lim.is_blocked("5.6.7.8")
    now[0] = 11.0
    assert not lim.is_blocked("1.2.3.4")


def test_limiter_memory_is_bounded():
    lim = AuthFailureLimiter(max_failures=1, window_sec=60, max_keys=50)
    for i in range(500):
        lim.record_failure(f"ip-{i}")
    assert len(lim._failures) <= 50


# ── Endpoints ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/api/v1/trigger", "/api/v1/notify"])
def test_non_ascii_token_is_401_not_500(path):
    r = _app(*ALL).post(path, json=GOOD, headers={"x-api-token": "пароль".encode()})
    assert r.status_code == 401


def test_missing_token_is_401():
    assert _app(*ALL).post("/api/v1/trigger", json=GOOD).status_code == 401


def test_reload_non_ascii_token_is_401():
    assert _app(*ALL).post("/api/v1/mappings/reload", headers={"x-api-token": "пароль".encode()}).status_code == 401


def test_mm_action_non_ascii_secret_is_401():
    r = _app(*ALL).post("/api/v1/mm/action", json={}, headers={"x-mm-action-secret": "пароль".encode()})
    assert r.status_code == 401


def test_bitrix_non_ascii_secret_is_401():
    r = _app(*ALL).post("/api/v1/bitrix/event?secure=пароль", json={})
    assert r.status_code == 401


def test_repeated_bad_tokens_get_throttled_even_for_the_right_token():
    client = _app(*ALL)
    for _ in range(3):
        assert client.post("/api/v1/trigger", json=GOOD, headers={"x-api-token": "wrong"}).status_code == 401

    blocked = client.post("/api/v1/trigger", json=GOOD, headers={"x-api-token": TOKEN})
    assert blocked.status_code == 429
    assert "retry-after" in blocked.headers


def test_throttle_is_shared_across_secret_endpoints():
    client = _app(*ALL)
    for _ in range(3):
        client.post("/api/v1/mm/action", json={}, headers={"x-mm-action-secret": "wrong"})
    assert client.post("/api/v1/mappings/reload", headers={"x-api-token": TOKEN}).status_code == 429


@pytest.mark.parametrize(
    "body",
    [
        {"external_user_id": "u1", "text": ""},
        {"external_user_id": "u1", "text": "x" * 32_001},
        {"external_user_id": "", "text": "hi"},
        {"external_user_id": "u" * 129, "text": "hi"},
        {"external_user_id": "u1", "text": "hi", "provider": "p" * 33},
        {"external_user_id": "u1", "text": "hi", "session_key": "bad key\n"},
        {"external_user_id": "u1", "text": "hi", "session_key": "k" * 129},
    ],
)
def test_trigger_rejects_invalid_input(body):
    r = _app(*ALL).post("/api/v1/trigger", json=body, headers={"x-api-token": TOKEN})
    assert r.status_code == 422


def test_notify_rejects_oversized_text():
    body = {"external_user_id": "u1", "text": "x" * 32_001}
    assert _app(*ALL).post("/api/v1/notify", json=body, headers={"x-api-token": TOKEN}).status_code == 422


# ── Body size cap ──────────────────────────────────────────────────────────────


def test_oversized_body_is_rejected_with_413():
    client = _app(*ALL, max_body=1000)
    r = client.post("/api/v1/trigger", content=b"x" * 5000, headers={"x-api-token": TOKEN})
    assert r.status_code == 413


def test_chunked_oversized_body_is_rejected_with_413():
    def chunks():
        for _ in range(10):
            yield b"x" * 500

    r = _app(*ALL, max_body=1000).post("/api/v1/trigger", content=chunks(), headers={"x-api-token": TOKEN})
    assert r.status_code == 413


def test_small_body_passes_through():
    r = _app(*ALL, max_body=1000).post("/api/v1/trigger", json=GOOD, headers={"x-api-token": "wrong"})
    assert r.status_code == 401  # reached the handler
