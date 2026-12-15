"""Operational endpoints must not leak internals or be open to anyone who can reach the port."""

import logging
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import make_asgi_app

from src.api.auth import MetricsGuard
from src.api.mm_action import router as mm_router
from src.core.config import settings
from src.utils.health import health_router, init_health
from src.utils.log_redaction import RedactQuerySecretsFilter

TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    import src.api.auth as auth

    monkeypatch.setattr(settings, "api_token", TOKEN)
    monkeypatch.setattr(settings, "observability_public", False)
    monkeypatch.setattr(settings, "mm_action_shared_secret", "mm-secret-value")
    monkeypatch.setattr(auth, "limiter", auth.AuthFailureLimiter(max_failures=50, window_sec=60))


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(health_router)
    app.include_router(mm_router)
    app.mount("/metrics", MetricsGuard(make_asgi_app()))
    init_health(MagicMock(active_count=3))
    return TestClient(app, raise_server_exceptions=False)


# ── /health/ready ──────────────────────────────────────────────────────────────


def test_ready_does_not_leak_database_error(monkeypatch):
    def broken():
        raise RuntimeError("password authentication failed for user router at 10.0.0.5:5432")

    monkeypatch.setattr("src.utils.health.async_session_factory", broken)
    resp = _client().get("/health/ready")

    assert resp.status_code == 503
    assert resp.json()["database"] == "down"
    assert "10.0.0.5" not in resp.text and "password" not in resp.text


# ── /health/detail and /metrics ────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/health/detail", "/metrics"])
def test_operational_endpoints_require_a_token(path):
    client = _client()
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"x-api-token": "wrong"}).status_code == 401
    assert client.get(path, headers={"x-api-token": "пароль".encode()}).status_code == 401


@pytest.mark.parametrize("path", ["/health/detail", "/metrics"])
def test_operational_endpoints_accept_token_or_bearer(path):
    client = _client()
    assert client.get(path, headers={"x-api-token": TOKEN}).status_code == 200
    assert client.get(path, headers={"authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get(path, headers={"authorization": f"Basic {TOKEN}"}).status_code == 401


@pytest.mark.parametrize("path", ["/health/detail", "/metrics"])
def test_operational_endpoints_can_be_made_public(monkeypatch, path):
    monkeypatch.setattr(settings, "observability_public", True)
    assert _client().get(path).status_code == 200


def test_unset_api_token_keeps_operational_endpoints_closed(monkeypatch):
    monkeypatch.setattr(settings, "api_token", "")
    assert _client().get("/metrics", headers={"x-api-token": ""}).status_code == 401


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_liveness_and_readiness_stay_open(path):
    assert _client().get(path).status_code in (200, 503)


def test_bearer_also_works_for_control_plane_endpoints():
    from src.api.trigger import router as trigger_router

    app = FastAPI()
    app.include_router(trigger_router)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/api/v1/trigger", json={"external_user_id": "u", "text": "hi"}, headers={"authorization": "Bearer nope"}
    )
    assert resp.status_code == 401


# ── access-log redaction ───────────────────────────────────────────────────────


def _record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "POST", path, "1.1", 200), None
    )


@pytest.mark.parametrize(
    "path,leaked",
    [
        ("/api/v1/mm/action?secret=supersecret", "supersecret"),
        ("/api/v1/bitrix/event?secure=abc123&x=1", "abc123"),
        ("/api/v1/bitrix/event?x=1&access_token=tok-456", "tok-456"),
        ("/a?SECRET=Upper", "Upper"),
    ],
)
def test_access_log_redacts_secret_query_params(path, leaked):
    rec = _record(path)
    assert RedactQuerySecretsFilter().filter(rec) is True
    assert leaked not in rec.getMessage()
    assert "[REDACTED]" in rec.getMessage()


def test_access_log_keeps_harmless_queries_untouched():
    rec = _record("/api/v1/trigger?page=2&sort=asc")
    RedactQuerySecretsFilter().filter(rec)
    assert "page=2&sort=asc" in rec.getMessage()


def test_filter_tolerates_unexpected_record_shapes():
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "plain message", None, None)
    assert RedactQuerySecretsFilter().filter(rec) is True


# ── mm_action payload shape ────────────────────────────────────────────────────


@pytest.mark.parametrize("body", [[], "text", 5, {"context": "not-a-dict"}])
def test_mm_action_rejects_unexpected_payload_shapes(body):
    resp = _client().post("/api/v1/mm/action", json=body, headers={"x-mm-action-secret": "mm-secret-value"})
    assert resp.status_code == 400
