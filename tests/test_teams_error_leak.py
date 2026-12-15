"""Failed Teams uploads must not echo host paths or HTTP internals into the chat."""

import asyncio
import json

import httpx
import pytest

import src.services.file_manager as fm_mod
from src.services.teams import TeamsAdapter, _PendingUpload

SECRET_PATH = "/configs/11111111-2222-3333-4444-555555555555/workspace/output/missing.txt"


@pytest.fixture(autouse=True)
def _hosts(monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "teams_allowed_download_hosts", "upload.test")


def _run_failed_consent(path: str, put_error: Exception | None = None) -> list[str]:
    texts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.method == "PUT":
            raise put_error or AssertionError("PUT should not happen")
        texts.append(json.loads(request.content).get("text", ""))
        return httpx.Response(200, json={"id": "a"})

    async def run():
        adapter = TeamsAdapter(app_id="app", app_password="pw", oauth_url="https://oauth.test/token")
        adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        adapter.register_service_url("conv-1", "https://smba.trafficmanager.net/teams")
        adapter._pending_uploads["up-1"] = _PendingUpload(
            conversation_id="conv-1", host_path=path, filename="missing.txt", text="", root_id="", created_at=1e12
        )
        value = {
            "action": "accept",
            "context": {"upload_id": "up-1"},
            "uploadInfo": {"uploadUrl": "https://upload.test/session/abc"},
        }
        try:
            await adapter.handle_file_consent(value, "conv-1")
        finally:
            await adapter.stop()

    asyncio.run(run())
    return texts


def test_missing_file_error_does_not_reveal_host_path():
    texts = _run_failed_consent(SECRET_PATH)
    joined = " ".join(texts)
    assert "failed" in joined.lower()
    assert "/configs" not in joined and "11111111" not in joined


def test_transport_error_does_not_reveal_internal_details(tmp_path):
    f = tmp_path / "ok.txt"
    f.write_bytes(b"data")
    texts = _run_failed_consent(str(f), put_error=httpx.ConnectError("connect to 10.1.2.3:443 refused"))
    joined = " ".join(texts)
    assert "failed" in joined.lower()
    assert "10.1.2.3" not in joined
