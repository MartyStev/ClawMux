"""Tests for Teams outbound files: FileConsentCard → uploadUrl PUT → file.info card."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import src.services.file_manager as fm_mod
from src.api.teams import teams_webhook_messages
from src.services.chat_adapter import ProviderRegistry
from src.services.teams import _CONTENT_TYPE_FILE_CONSENT, _CONTENT_TYPE_FILE_INFO, TeamsAdapter

FILE_BYTES = b"quarterly report bytes\n" * 20


@pytest.fixture(autouse=True)
def _allow_upload_host(monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "teams_allowed_download_hosts", "upload.test")


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(tmp_path))
    monkeypatch.setattr(fm_mod.settings, "attachment_max_size_mb", 1)
    return tmp_path


def _mk_adapter(handler) -> TeamsAdapter:
    adapter = TeamsAdapter(app_id="app", app_password="pw", oauth_url="https://oauth.test/token")
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return adapter


def _oauth(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "bot-token", "expires_in": 3600})


def _activity_responder(requests: list):
    """Captures posted activities and returns a MockTransport handler."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth(request)
        requests.append(request)
        return httpx.Response(200, json={"id": f"act-{len(requests)}"})

    return handler


def _posted_activity(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())


# ── Consent card creation ─────────────────────────────────────────────────────


def test_send_post_with_files_creates_consent_card(workspace):
    path = workspace / "report.txt"
    path.write_bytes(FILE_BYTES)
    requests: list = []

    async def run():
        adapter = _mk_adapter(_activity_responder(requests))
        act_id = await adapter.send_post_with_files("conv-1", "Ваш отчёт готов", [str(path)], root_id="root-9")
        await adapter.stop()
        return adapter, act_id

    adapter, act_id = asyncio.run(run())

    assert act_id == "act-1"
    assert len(requests) == 1
    activity = _posted_activity(requests[0])
    assert activity["text"] == "Ваш отчёт готов"
    assert activity["replyToId"] == "root-9"
    att = activity["attachments"][0]
    assert att["contentType"] == _CONTENT_TYPE_FILE_CONSENT
    assert att["name"] == "report.txt"
    assert att["content"]["sizeInBytes"] == len(FILE_BYTES)
    upload_id = att["content"]["acceptContext"]["upload_id"]
    assert upload_id in adapter._pending_uploads
    assert adapter._pending_uploads[upload_id].filename == "report.txt"


def test_send_post_with_files_no_paths_sends_plain_reply(workspace):
    requests: list = []

    async def run():
        adapter = _mk_adapter(_activity_responder(requests))
        await adapter.send_post_with_files("conv-1", "text only", [])
        await adapter.stop()

    asyncio.run(run())
    activity = _posted_activity(requests[0])
    assert activity["text"] == "text only"
    assert "attachments" not in activity


def test_send_post_with_files_multiple_cards_caption_once(workspace):
    p1 = workspace / "a.txt"
    p2 = workspace / "b.txt"
    p1.write_bytes(b"AAA")
    p2.write_bytes(b"BBB")
    requests: list = []

    async def run():
        adapter = _mk_adapter(_activity_responder(requests))
        try:
            await adapter.send_post_with_files("conv-1", "два файла", [str(p1), str(p2)])
        finally:
            await adapter.stop()

    asyncio.run(run())
    acts = [_posted_activity(r) for r in requests]
    assert len(acts) == 2
    assert acts[0].get("text") == "два файла"
    assert "text" not in acts[1]
    names = [a["attachments"][0]["name"] for a in acts]
    assert names == ["a.txt", "b.txt"]


def test_send_post_with_files_missing_or_oversized(workspace):
    requests: list = []
    big = workspace / "big.bin"
    big.write_bytes(b"x" * (2 * 1024 * 1024))  # limit is 1 MB in fixture

    async def run():
        adapter = _mk_adapter(_activity_responder(requests))
        try:
            await adapter.send_post_with_files("conv-1", "hi", [str(workspace / "ghost.pdf"), str(big)])
        finally:
            await adapter.stop()

    asyncio.run(run())
    texts = [_posted_activity(r).get("text", "") for r in requests]
    assert any("ghost.pdf" in t for t in texts)
    assert any("over the 1 MB limit" in t for t in texts)
    assert all("attachments" not in _posted_activity(r) for r in requests)


# ── Consent handling ──────────────────────────────────────────────────────────


def _accept_value(upload_id: str) -> dict:
    return {
        "type": "fileUpload",
        "action": "accept",
        "context": {"upload_id": upload_id},
        "uploadInfo": {
            "contentUrl": "https://contoso.sharepoint.com/.../report.txt",
            "name": "report.txt",
            "uploadUrl": "https://upload.test/onedrive/session/abc",
            "uniqueId": "UID-123",
            "fileType": "txt",
        },
    }


def test_consent_accept_uploads_and_sends_file_info_card(workspace):
    path = workspace / "report.txt"
    path.write_bytes(FILE_BYTES)
    put_ok: dict[str, bytes | str] = {}
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth(request)
        if request.method == "PUT":
            put_ok["body"] = request.content
            put_ok["range"] = request.headers.get("content-range", "")
            put_ok["ctype"] = request.headers.get("content-type", "")
            put_ok["auth"] = request.headers.get("authorization", "")
            return httpx.Response(201, json={})
        requests.append(request)
        return httpx.Response(200, json={"id": f"act-{len(requests)}"})

    async def run():
        adapter = _mk_adapter(handler)
        await adapter.send_post_with_files("conv-1", "отчёт", [str(path)])
        upload_id = next(iter(adapter._pending_uploads))
        result = await adapter.handle_file_consent(_accept_value(upload_id), "conv-1")
        pending_after = dict(adapter._pending_uploads)
        await adapter.stop()
        return result, pending_after

    result, pending_after = asyncio.run(run())
    assert result == {"status": 200}
    # PUT went to the one-time uploadUrl with range header, no bot token leaked
    assert put_ok["body"] == FILE_BYTES
    assert put_ok["range"] == f"bytes 0-{len(FILE_BYTES) - 1}/{len(FILE_BYTES)}"
    assert put_ok["ctype"] == "application/octet-stream"
    assert put_ok["auth"] == ""
    # requests[0] was the consent card; the final activity is a file.info card
    activity = _posted_activity(requests[-1])
    att = activity["attachments"][0]
    assert att["contentType"] == _CONTENT_TYPE_FILE_INFO
    assert att["content"] == {"uniqueId": "UID-123", "fileType": "txt"}
    assert att["contentUrl"].startswith("https://contoso.sharepoint.com")
    assert activity["text"] == "отчёт"
    # Pending upload consumed
    assert pending_after == {}


def test_consent_accept_upload_failure_notifies_user(workspace):
    path = workspace / "report.txt"
    path.write_bytes(FILE_BYTES)
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth(request)
        if request.method == "PUT":
            return httpx.Response(403)
        requests.append(request)
        return httpx.Response(200, json={"id": f"act-{len(requests)}"})

    async def run():
        adapter = _mk_adapter(handler)
        await adapter.send_post_with_files("conv-1", "x", [str(path)])
        upload_id = next(iter(adapter._pending_uploads))
        await adapter.handle_file_consent(_accept_value(upload_id), "conv-1")
        await adapter.stop()

    asyncio.run(run())
    texts = [_posted_activity(r).get("text", "") for r in requests]
    assert any("failed" in t.lower() for t in texts)


def test_consent_decline_and_unknown_upload(workspace):
    path = workspace / "report.txt"
    path.write_bytes(FILE_BYTES)
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth(request)
        if request.method == "PUT":
            raise AssertionError("must not upload on decline")
        requests.append(request)
        return httpx.Response(200, json={"id": f"act-{len(requests)}"})

    async def run():
        adapter = _mk_adapter(handler)
        await adapter.send_post_with_files("conv-1", "x", [str(path)])
        upload_id = next(iter(adapter._pending_uploads))
        await adapter.handle_file_consent({"action": "decline", "context": {"upload_id": upload_id}}, "conv-1")
        await adapter.handle_file_consent({"action": "accept", "context": {"upload_id": "stale"}}, "conv-1")
        await adapter.stop()

    asyncio.run(run())
    texts = [_posted_activity(r).get("text", "") for r in requests[1:]]
    assert any("was not sent" in t for t in texts)  # decline acknowledged
    assert any("expired" in t for t in texts)  # unknown upload_id handled


def test_consent_rejects_non_https_upload_url(workspace):
    path = workspace / "report.txt"
    path.write_bytes(FILE_BYTES)
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth(request)
        if request.method == "PUT":
            raise AssertionError("must not PUT to non-https")
        requests.append(request)
        return httpx.Response(200, json={"id": f"act-{len(requests)}"})

    async def run():
        adapter = _mk_adapter(handler)
        await adapter.send_post_with_files("conv-1", "x", [str(path)])
        upload_id = next(iter(adapter._pending_uploads))
        value = _accept_value(upload_id)
        value["uploadInfo"]["uploadUrl"] = "http://evil.test/steal"
        await adapter.handle_file_consent(value, "conv-1")
        await adapter.stop()

    asyncio.run(run())
    texts = [_posted_activity(r).get("text", "") for r in requests[1:]]
    assert any("unsafe upload URL" in t for t in texts)


# ── Webhook invoke routing ────────────────────────────────────────────────────


def test_webhook_routes_file_consent_invoke(monkeypatch):
    monkeypatch.setattr("src.api.teams.verify_inbound_token", lambda authorization: None)

    handled: list = []
    registry = ProviderRegistry()

    class _FakeTeams(TeamsAdapter):
        @property
        def name(self) -> str:
            return "teams"

        async def handle_file_consent(self, value, conversation_id):
            handled.append((value, conversation_id))
            return {"status": 200}

    adapter = _FakeTeams.__new__(_FakeTeams)
    registry.register(adapter)
    app = SimpleNamespace(state=SimpleNamespace(router=None, registry=registry))

    class _JSON:
        async def json(self):
            return {
                "type": "invoke",
                "name": "fileConsent/invoke",
                "serviceUrl": "https://smba.trafficmanager.net/teams/",
                "conversation": {"id": "conv-77"},
                "from": {"id": "29:user"},
                "value": {"action": "accept", "context": {"upload_id": "u1"}, "uploadInfo": {}},
            }

    request = SimpleNamespace(headers={}, app=app, json=_JSON().json)

    async def run():
        resp = await teams_webhook_messages(request)
        await asyncio.sleep(0)
        return resp

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert json.loads(resp.body) == {}
    assert handled and handled[0][0]["context"]["upload_id"] == "u1"
    assert handled[0][1] == "conv-77"


def test_webhook_non_message_activities_still_200(monkeypatch):
    monkeypatch.setattr("src.api.teams.verify_inbound_token", lambda authorization: None)
    app = SimpleNamespace(state=SimpleNamespace(router=None, registry=None))

    class _JSON:
        async def json(self):
            return {"type": "ping", "serviceUrl": "https://smba.trafficmanager.net/teams/"}

    request = SimpleNamespace(headers={}, app=app, json=_JSON().json)

    async def run():
        return await teams_webhook_messages(request)

    resp = asyncio.run(run())
    assert resp.status_code == 200
