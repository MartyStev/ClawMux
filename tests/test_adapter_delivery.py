"""Exercise provider boundaries with fake transports and real routing code."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.core.config import settings
from src.router import Router
from src.services.bitrix import BitrixAdapter
from src.services.dify_client import DifyClient
from src.services.mapping import DeviceCredentials, MappingStorage
from src.services.mattermost import MattermostClient
from src.services.slack import SlackAdapter
from src.services.telegram import TelegramAdapter
from src.services.vk_teams import VkTeamsAdapter
from src.utils.tasks import drain_background_tasks


@pytest.mark.anyio
async def test_mattermost_real_adapter_sends_file_to_original_thread(sqlite_db, tmp_path, monkeypatch):
    uid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))
    monkeypatch.setattr(settings, "mattermost_url", "https://chat.invalid")
    monkeypatch.setattr(settings, "mattermost_token", "test-token")
    output = tmp_path / uid / "workspace/output"
    output.mkdir(parents=True)
    (output / "report.pdf").write_bytes(b"report-data")
    mapping = MappingStorage()
    await mapping.bind_user_instance(
        "mattermost", "user", uid, "ws://mock/ws", DeviceCredentials("d", "p", "k", "t", "g")
    )
    requests = []
    uploaded = asyncio.Event()
    incoming = asyncio.Queue()
    socket = MagicMock()
    socket.protocol.state.name = "OPEN"
    socket.send = AsyncMock()
    socket.close = AsyncMock()

    async def frames():
        while True:
            yield await incoming.get()

    socket.__aiter__.side_effect = frames
    connection = MagicMock()
    connection.__aenter__.return_value = socket
    monkeypatch.setattr("src.services.mattermost.websockets.connect", lambda url: connection)

    async def transport(self, request, **kwargs):
        path = request.url.path
        if path.endswith("/files"):
            assert b"report-data" in await request.aread()
            return httpx.Response(200, json={"file_infos": [{"id": "fid"}]}, request=request)
        if path.endswith("/posts"):
            body = json.loads(request.content)
            requests.append(body)
            if body.get("file_ids"):
                uploaded.set()
        if path.endswith("/posts/post"):
            return httpx.Response(503, request=request)
        return httpx.Response(200, json={"id": "bot" if path.endswith("/users/me") else "post"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    mm = MattermostClient()
    gateway = MagicMock()
    gateway.get_cached_info.return_value = None
    gateway.send_message = AsyncMock(return_value=("", ["/home/node/.openclaw/workspace/output/report.pdf"]))
    router = Router(mapping, gateway, mm)
    listener = asyncio.create_task(mm.start(router.handle_event))
    try:
        for author in ("bot", "user"):
            post = {"id": "p", "channel_id": "room", "user_id": author, "message": "report", "root_id": "thread"}
            incoming.put_nowait(json.dumps({"event": "posted", "data": {"post": json.dumps(post)}}))
        await asyncio.wait_for(uploaded.wait(), timeout=2)
        assert mm.is_connected
        await mm.send_typing("room", "thread")
        assert await mm.get_or_create_dm_channel("user") == "post"
        assert requests[-1] == {"channel_id": "room", "message": "", "file_ids": ["fid"], "root_id": "thread"}
        assert "File" in requests[-2]["message"]
        assert await mapping.get_channel("mattermost", "user") == "room"
        gateway.send_message.assert_awaited_once()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await drain_background_tasks(1)
        await mm.stop()


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["bitrix", "slack", "vk_teams"])
async def test_unsupported_upload_never_publishes_paths_and_failed_edits_are_reported(monkeypatch, provider):
    requests = []

    async def transport(self, request, **kwargs):
        requests.append((str(request.url), request.content))
        edit = any(action in request.url.path for action in (".update", "editText"))
        payload = {"ok": False, "error": "failed"} if edit else {"ok": True, "result": 123, "ts": "123", "msgId": "123"}
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    adapter = {
        "bitrix": lambda: BitrixAdapter("https://chat.invalid", 1),
        "slack": lambda: SlackAdapter("fake", "fake"),
        "vk_teams": lambda: VkTeamsAdapter("fake"),
    }[provider]()
    try:
        assert await adapter.send_post_with_files("room", "hi", ["/configs/secret/document.pdf"], "thread") == "123"
        assert "secret" not in repr(requests)
        assert "supported" in repr(requests)
        with pytest.raises(RuntimeError):
            await adapter.update_reply("123", "answer", "room")
    finally:
        await adapter.stop()


@pytest.mark.anyio
async def test_dify_stream_keeps_context_per_provider(monkeypatch):
    payloads = []

    async def transport(self, request, **kwargs):
        body = json.loads(request.content)
        payloads.append(body)
        events = [
            {"event": "ping"},
            {"event": "message", "conversation_id": "ctx-" + body["user"], "answer": "hello"},
            {"event": "agent_message", "answer": " world"},
            {"event": "message_end"},
        ]
        data = "".join(f"data: {json.dumps(item)}\n\n" for item in events)
        return httpx.Response(200, text=data, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    client = DifyClient("https://mock.invalid", "fake")
    stream = AsyncMock()
    try:
        for user in ("telegram:one", "bitrix:one", "telegram:one"):
            assert await client.chat(user, "question", on_stream=stream) == "hello world"
        assert [p["conversation_id"] for p in payloads] == ["", "", "ctx-telegram:one"]
        assert client.get_conversation_id("bitrix:one") == "ctx-bitrix:one"
        stream.assert_awaited_with("hello world")
    finally:
        client.clear_conversation("bitrix:one")
        client.clear_conversation("telegram:one")


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["telegram", "vk_teams"])
async def test_poll_adapter_resumes_after_restart_with_real_inbox(monkeypatch, sqlite_db, provider):
    from src.services.poll_cursor import PollCursorStore

    telegram = provider == "telegram"
    batch = (
        {
            "ok": True,
            "result": [
                {
                    "update_id": 54,
                    "message": {
                        "from": {"id": 42},
                        "message_id": 88,
                        "chat": {"id": 12},
                        "document": {"file_id": "attachment"},
                        "message_thread_id": 456,
                    },
                }
            ],
        }
        if telegram
        else {
            "ok": True,
            "events": [
                {
                    "eventId": 54,
                    "type": "newMessage",
                    "payload": {
                        "from": {"userId": 42},
                        "chat": {"chatId": 12},
                        "msgId": 88,
                        "parts": [{"type": "file", "payload": {"fileId": "attachment"}}],
                    },
                }
            ],
        }
    )
    delivered = asyncio.Queue()
    requests = []

    async def transport(self, request, **kwargs):
        if request.url.path.endswith(("getMe", "self/get")):
            return httpx.Response(200, json={"ok": True, "result": {"id": "bot"}, "userId": "bot"}, request=request)
        requests.append(request.url)
        if len(requests) > 1:
            await asyncio.Event().wait()
        return httpx.Response(200, json=batch, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    adapter = TelegramAdapter("fake") if telegram else VkTeamsAdapter("fake")
    try:
        await adapter.start(delivered.put)
        assert adapter.is_connected
        event = await asyncio.wait_for(delivered.get(), timeout=3)
        assert (event.provider, event.user_id, event.channel_id, event.file_ids) == (
            provider,
            "42",
            "12",
            ["attachment"],
        )
        assert event.delivery_key
        assert await PollCursorStore(provider).load() == 54
    finally:
        await adapter.stop_receiving()
        await drain_background_tasks(1)
        await adapter.stop()
    await PollCursorStore(provider).deliver_pending(delivered.put)
    assert delivered.empty()


@pytest.mark.anyio
async def test_missing_telegram_output_does_not_send_host_path(monkeypatch, tmp_path):
    adapter = TelegramAdapter("test")
    sent = []

    async def transport(self, request, **kwargs):
        sent.append(await request.aread())
        return httpx.Response(200, json={"result": {"message_id": 123}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    try:
        await adapter.send_post_with_files("room", "", [str(tmp_path / "missing.pdf")])
        assert sent and b"unavailable" in sent[0] and str(tmp_path).encode() not in sent[0]
    finally:
        await adapter.stop()
