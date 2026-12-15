"""SSRF / token-leak guards for Teams download, upload and consent URLs."""

import asyncio

import httpx
import pytest

import src.services.file_manager as fm_mod
from src.services.teams import TeamsAdapter, _PendingUpload
from src.services.teams_auth import is_allowed_download_url

UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(tmp_path))
    monkeypatch.setattr(fm_mod.settings, "teams_allowed_download_hosts", "sharepoint.com,svc.ms")
    monkeypatch.setattr(fm_mod.settings, "teams_allowed_service_url_hosts", "smba.trafficmanager.net")


def _adapter(handler) -> TeamsAdapter:
    adapter = TeamsAdapter(app_id="app", app_password="pw", oauth_url="https://oauth.test/token")
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return adapter


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://contoso.sharepoint.com/f", True),
        ("https://contoso-my.sharepoint.com/personal/x", True),
        ("https://sharepoint.com/f", True),
        ("https://smba.trafficmanager.net/teams/v3/attachments/1", True),
        ("https://attacker.example/f", False),
        ("https://sharepoint.com.attacker.example/f", False),
        ("https://notsharepoint.com/f", False),
        ("http://contoso.sharepoint.com/f", False),
        ("https://169.254.169.254/latest/meta-data", False),
        ("https://127.0.0.1/x", False),
        ("https://[::1]/x", False),
        ("", False),
    ],
)
def test_is_allowed_download_url(url, expected):
    assert is_allowed_download_url(url) is expected


def test_download_from_unlisted_host_is_rejected_without_any_request():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"x")

    async def run():
        adapter = _adapter(handler)
        try:
            return await adapter.download_attachments(
                [{"name": "a.txt", "content": {"downloadUrl": "https://attacker.example/steal", "accessToken": "t"}}],
                "conv-1",
                UUID,
            )
        finally:
            await adapter.stop()

    assert asyncio.run(run()) == []
    assert calls == []


def test_bot_token_is_sent_only_to_service_url_hosts():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "bot-token", "expires_in": 3600})
        seen[request.url.host] = request.headers.get("authorization", "")
        return httpx.Response(200, content=b"x")

    async def run():
        adapter = _adapter(handler)
        try:
            await adapter.download_attachments(
                [
                    {"name": "a.txt", "content": {"downloadUrl": "https://contoso.sharepoint.com/a"}},
                    {"name": "b.txt", "content": {"downloadUrl": "https://smba.trafficmanager.net/b"}},
                ],
                "conv-1",
                UUID,
            )
        finally:
            await adapter.stop()

    asyncio.run(run())
    assert seen["contoso.sharepoint.com"] == ""
    assert seen["smba.trafficmanager.net"] == "Bearer bot-token"


def test_connector_info_pointing_to_unlisted_host_is_rejected():
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "bot-token", "expires_in": 3600})
        return httpx.Response(200, json={"attachmentUrl": "https://attacker.example/steal"})

    async def run():
        adapter = _adapter(handler)
        adapter.register_service_url("conv-1", "https://smba.trafficmanager.net/teams")
        try:
            return await adapter.download_attachments([{"id": "att-1", "name": "a.txt"}], "conv-1", UUID)
        finally:
            await adapter.stop()

    assert asyncio.run(run()) == []
    assert "attacker.example" not in hosts


def _consent(adapter: TeamsAdapter, upload_url: str, conversation_id: str, path: str):
    adapter._pending_uploads["up-1"] = _PendingUpload(
        conversation_id="conv-1", host_path=path, filename="r.txt", text="", root_id="", created_at=1e12
    )
    value = {"action": "accept", "context": {"upload_id": "up-1"}, "uploadInfo": {"uploadUrl": upload_url}}
    return adapter.handle_file_consent(value, conversation_id)


def test_consent_upload_to_unlisted_host_is_not_put(tmp_path):
    f = tmp_path / "r.txt"
    f.write_bytes(b"secret")
    methods: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append((request.method, request.url.host))
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(200, json={"id": "a"})

    async def run():
        adapter = _adapter(handler)
        adapter.register_service_url("conv-1", "https://smba.trafficmanager.net/teams")
        try:
            await _consent(adapter, "https://attacker.example/put", "conv-1", str(f))
        finally:
            await adapter.stop()

    asyncio.run(run())
    assert ("PUT", "attacker.example") not in methods


def test_consent_from_other_conversation_does_not_upload_or_consume(tmp_path):
    f = tmp_path / "r.txt"
    f.write_bytes(b"secret")
    puts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(str(request.url))
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(200, json={"id": "a"})

    async def run():
        adapter = _adapter(handler)
        adapter.register_service_url("conv-evil", "https://smba.trafficmanager.net/teams")
        try:
            await _consent(adapter, "https://contoso.sharepoint.com/put", "conv-evil", str(f))
            return "up-1" in adapter._pending_uploads
        finally:
            await adapter.stop()

    still_pending = asyncio.run(run())
    assert puts == []
    assert still_pending is True
