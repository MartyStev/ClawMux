"""Tests for Teams inbound file downloads (webhook parsing + adapter download)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import src.services.file_manager as fm_mod
import src.services.teams as teams_mod
from src.api.teams import teams_webhook_messages
from src.services.chat_adapter import ChannelEvent, ProviderRegistry
from src.services.file_manager import DownloadedFile
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.teams import TeamsAdapter, parse_incoming_attachments

UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _allow_test_hosts(monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "teams_allowed_download_hosts", "files.test,sp.test,blob.test,d.test")


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(tmp_path))
    return tmp_path


def _mk_adapter(handler) -> TeamsAdapter:
    adapter = TeamsAdapter(app_id="app", app_password="pw", oauth_url="https://oauth.test/token")
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return adapter


def _oauth_ok(request: httpx.Request) -> httpx.Response:
    assert "client_credentials" in request.content.decode()
    return httpx.Response(200, json={"access_token": "bot-token", "expires_in": 3600})


# ── parse_incoming_attachments ────────────────────────────────────────────────


def test_parse_incoming_attachments_filters_cards():
    activity = {
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": {"type": "AdaptiveCard"}},
            {
                "contentType": "reference",
                "id": "att-1",
                "name": "report.pdf",
                "content": {"downloadUrl": "https://x/r"},
            },
            {
                "contentType": "application/vnd.microsoft.teams.file.download.info",
                "id": "att-2",
                "content": {"downloadUrl": "https://x/f", "accessToken": "tok"},
            },
            {"contentType": "image/png", "contentUrl": "https://x/pic.png", "id": "att-3"},
            "not-a-dict",
        ]
    }
    parsed = parse_incoming_attachments(activity)
    assert [a["id"] for a in parsed] == ["att-1", "att-2", "att-3"]


def test_parse_incoming_attachments_empty_activity():
    assert parse_incoming_attachments({}) == []
    assert parse_incoming_attachments({"attachments": None}) == []


def test_attachment_filename_extension_from_filetype():
    assert teams_mod._attachment_filename({"name": "budget", "content": {"fileType": ".xlsx"}}, 0) == "budget.xlsx"
    assert teams_mod._attachment_filename({"content": {}}, 2) == "teams_file_3"


# ── TeamsAdapter.download_attachments ─────────────────────────────────────────


def test_download_does_not_send_bot_token_to_download_host(workspace):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, content=b"PDFDATA", headers={"content-type": "application/pdf"})

    async def run():
        adapter = _mk_adapter(handler)
        try:
            return await adapter.download_attachments(
                [
                    {
                        "id": "a1",
                        "name": "report.pdf",
                        "contentType": "reference",
                        "content": {"downloadUrl": "https://files.test/dl/report.pdf"},
                    }
                ],
                conversation_id="conv-1",
                uuid=UUID,
            )
        finally:
            await adapter.stop()

    files = asyncio.run(run())

    assert seen["url"] == "https://files.test/dl/report.pdf"
    assert seen["auth"] == ""  # bot token only goes to serviceUrl hosts
    assert len(files) == 1
    f = files[0]
    assert f.filename == "report.pdf"
    assert f.size_bytes == 7
    assert f.mime_type == "application/pdf"
    assert f.container_path == f"{fm_mod.settings.container_workspace_root}/downloads/report.pdf"
    assert f.host_path == str(workspace / UUID / "workspace" / "downloads" / "report.pdf")
    assert Path(f.host_path).read_bytes() == b"PDFDATA"


def test_download_prefers_scoped_access_token(workspace):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})

    async def run():
        adapter = _mk_adapter(handler)  # no /token route → must not fetch bot token
        try:
            return await adapter.download_attachments(
                [
                    {
                        "name": "notes.txt",
                        "content": {"downloadUrl": "https://sp.test/f", "accessToken": "Bearer scoped"},
                    }
                ],
                "conv-1",
                "u",
            )
        finally:
            await adapter.stop()

    files = asyncio.run(run())
    assert seen["auth"] == "Bearer scoped"
    assert files[0].filename == "notes.txt"


def test_download_adds_bearer_prefix_to_raw_token(workspace):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, content=b"x")

    async def run():
        adapter = _mk_adapter(handler)
        try:
            await adapter.download_attachments(
                [{"name": "f.bin", "content": {"downloadUrl": "https://sp.test/f", "accessToken": "rawtok"}}],
                "conv-1",
                "u",
            )
        finally:
            await adapter.stop()

    asyncio.run(run())
    assert seen["auth"] == "Bearer rawtok"


def test_download_connector_fallback_original_base_url(workspace):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        if request.url.path.endswith("/v3/attachments/att-9"):
            assert request.headers["authorization"] == "Bearer bot-token"
            return httpx.Response(
                200,
                json={"name": "deck.pptx", "type": "file", "originalBaseUrl": "https://blob.test/att-9"},
            )
        if request.url.path == "/att-9/views/original":
            return httpx.Response(200, content=b"SLIDES", headers={"content-type": "application/vnd.ms-powerpoint"})
        raise AssertionError(f"unexpected URL {request.url}")

    async def run():
        adapter = _mk_adapter(handler)
        adapter.register_service_url("conv-1", "https://smba.trafficmanager.net/teams")
        try:
            return await adapter.download_attachments([{"id": "att-9", "name": "deck.pptx"}], "conv-1", "u1")
        finally:
            await adapter.stop()

    files = asyncio.run(run())
    assert files[0].filename == "deck.pptx"
    assert Path(files[0].host_path).read_bytes() == b"SLIDES"


def test_download_connector_fallback_direct_view_when_info_unavailable(workspace):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        if request.url.path.endswith("/v3/attachments/att-5"):
            return httpx.Response(500)
        if request.url.path.endswith("/v3/attachments/att-5/views/original"):
            assert request.headers["authorization"] == "Bearer bot-token"
            return httpx.Response(200, content=b"OK")
        raise AssertionError(f"unexpected URL {request.url}")

    async def run():
        adapter = _mk_adapter(handler)
        try:
            return await adapter.download_attachments([{"id": "att-5", "name": "a.txt"}], "conv-9", "u2")
        finally:
            await adapter.stop()

    files = asyncio.run(run())
    assert files[0].filename == "a.txt"
    assert Path(files[0].host_path).read_bytes() == b"OK"


def test_download_skips_oversized_by_declared_size(workspace, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "attachment_max_size_mb", 1)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not download when declared size exceeds limit")

    async def run():
        adapter = _mk_adapter(handler)
        try:
            return await adapter.download_attachments(
                [
                    {
                        "name": "big.bin",
                        "content": {"downloadUrl": "https://d.test/b", "fileSize": 5 * 1024 * 1024},
                    }
                ],
                "conv",
                "u",
            )
        finally:
            await adapter.stop()

    assert asyncio.run(run()) == []
    assert not (workspace / "u" / "workspace" / "downloads").exists()


def test_download_stream_cap_aborts_and_removes_partial_file(workspace, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "attachment_max_size_mb", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        return httpx.Response(200, content=b"z" * 4096)

    async def run():
        adapter = _mk_adapter(handler)
        try:
            return await adapter.download_attachments(
                [{"name": "grow.bin", "content": {"downloadUrl": "https://d.test/g"}}], "conv", "u3"
            )
        finally:
            await adapter.stop()

    assert asyncio.run(run()) == []
    d = workspace / "u3" / "workspace" / "downloads"
    assert not d.exists() or not list(d.glob("*"))


def test_download_rejects_insecure_and_unresolvable(workspace):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        return httpx.Response(404)

    async def run():
        adapter = _mk_adapter(handler)
        try:
            return await adapter.download_attachments(
                [
                    # non-https downloadUrl → rejected before any request
                    {"name": "insecure", "content": {"downloadUrl": "http://d.test/x"}},
                    # connector endpoints 404 → nothing saved
                    {"id": "missing", "name": "gone.txt"},
                ],
                "conv",
                "u4",
            )
        finally:
            await adapter.stop()

    assert asyncio.run(run()) == []


def test_download_collision_gets_unique_suffix(workspace):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return _oauth_ok(request)
        return httpx.Response(200, content=b"v2")

    att = {"name": "same.txt", "content": {"downloadUrl": "https://d.test/s"}}

    async def run():
        adapter = _mk_adapter(handler)
        try:
            first = await adapter.download_attachments([att], "conv", "u5")
            second = await adapter.download_attachments([att], "conv", "u5")
            return first, second
        finally:
            await adapter.stop()

    first, second = asyncio.run(run())
    assert first[0].host_path != second[0].host_path
    assert second[0].filename.startswith("same_")
    assert Path(second[0].host_path).read_bytes() == b"v2"


# ── Webhook wiring ────────────────────────────────────────────────────────────


def _fake_request(payload: dict, app) -> SimpleNamespace:
    class _JSON:
        async def json(self):
            return payload

    return SimpleNamespace(headers={}, app=app, json=_JSON().json)


def test_teams_webhook_passes_structured_attachments(monkeypatch):
    monkeypatch.setattr("src.api.teams.verify_inbound_token", lambda authorization: None)

    captured: list[ChannelEvent] = []

    class _Router:
        async def handle_event(self, event: ChannelEvent) -> None:
            captured.append(event)

    registry = ProviderRegistry()
    app = SimpleNamespace(state=SimpleNamespace(router=_Router(), registry=registry))

    payload = {
        "type": "message",
        "id": "act-1",
        "serviceUrl": "https://smba.trafficmanager.net/teams/",
        "from": {"id": "29:user"},
        "conversation": {"id": "conv-1"},
        "text": "вот файл",
        "attachments": [
            {
                "contentType": "reference",
                "id": "att-1",
                "name": "report.pdf",
                "content": {"downloadUrl": "https://x/r"},
            },
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": {}},
        ],
    }

    async def run():
        await teams_webhook_messages(_fake_request(payload, app))
        await asyncio.sleep(0)  # let the fire-and-forget task run

    asyncio.run(run())

    assert len(captured) == 1
    event = captured[0]
    assert event.provider == "teams"
    assert [a["id"] for a in event.attachments] == ["att-1"]
    assert event.file_ids == ["att-1"]


# ── Router Route A branch ─────────────────────────────────────────────────────


def _instance_info() -> InstanceInfo:
    return InstanceInfo(
        instance_url=f"ws://test:123/{UUID}/ws",
        credentials=DeviceCredentials(
            device_id="dev",
            public_key_b64="pub",
            private_key_b64="priv",
            device_token="dt",
            gateway_token="gt",
        ),
    )


def _teams_router(adapter):
    """Router wired with mocks for a Teams-only deployment (no Mattermost)."""
    from src.router import Router

    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = _instance_info()
    ws_manager = MagicMock()
    ws_manager.send_message = AsyncMock(return_value=("openclaw response", []))
    ws_manager.get_cached_info.return_value = None

    providers = ProviderRegistry()
    providers.register(adapter)
    router = Router(mapping, ws_manager, providers=providers)
    router._typing_loop = AsyncMock()
    return router, mapping, ws_manager


def test_route_a_prefers_adapter_download_for_teams(workspace):
    adapter = AsyncMock()
    adapter.name = "teams"
    adapter.send_reply.return_value = "placeholder-id"
    downloaded = [
        DownloadedFile(
            filename="report.pdf",
            host_path=f"{workspace}/{UUID}/workspace/downloads/report.pdf",
            container_path="/home/node/.openclaw/workspace/downloads/report.pdf",
            size_bytes=2048,
            mime_type="application/pdf",
        )
    ]
    adapter.download_attachments = AsyncMock(return_value=downloaded)
    router, _mapping, ws_manager = _teams_router(adapter)

    attachments = [{"id": "att-1", "content": {"downloadUrl": "https://x/r"}}]
    event = ChannelEvent(
        provider="teams",
        user_id="29:user",
        channel_id="conv-1",
        text="документ во вложении",
        post_id="act-1",
        file_ids=["att-1"],
        attachments=attachments,
    )
    asyncio.run(router.handle_event(event))

    adapter.download_attachments.assert_awaited_once_with(attachments, "conv-1", UUID)
    sent_message = ws_manager.send_message.call_args.kwargs["message"]
    assert "документ во вложении" in sent_message
    assert "[SYSTEM: the user attached" in sent_message
    assert "downloads/report.pdf" in sent_message


def test_route_a_teams_without_file_manager_still_downloads(workspace):
    # Teams-only deployment: self.file_manager must be None, adapter path works.
    adapter = AsyncMock()
    adapter.name = "teams"
    adapter.send_reply.return_value = "post-1"
    adapter.download_attachments = AsyncMock(return_value=[])
    router, _mapping, _ws = _teams_router(adapter)
    assert router.file_manager is None
    assert router.mattermost is None

    event = ChannelEvent(
        provider="teams",
        user_id="29:user",
        channel_id="conv-1",
        text="файл без поддержки в MM",
        post_id="act-2",
        file_ids=["att-1"],
        attachments=[{"id": "att-1"}],
    )
    asyncio.run(router.handle_event(event))
    adapter.download_attachments.assert_awaited_once()


def test_route_a_mattermost_file_ids_still_use_file_manager(workspace):
    adapter = AsyncMock()
    adapter.name = "mattermost"
    adapter.send_reply.return_value = "post-1"
    adapter.download_attachments = AsyncMock()  # must NOT be used for MM ids
    router, _mapping, _ws = _teams_router(adapter)
    router.file_manager = MagicMock()
    router.file_manager.download_attachments = AsyncMock(return_value=[])

    event = ChannelEvent(
        provider="mattermost",
        user_id="user-1",
        channel_id="chan-1",
        text="hello",
        post_id="post-1",
        file_ids=["mmfile-1"],
    )
    asyncio.run(router.handle_event(event))

    router.file_manager.download_attachments.assert_awaited_once_with(["mmfile-1"], UUID)
    adapter.download_attachments.assert_not_awaited()
