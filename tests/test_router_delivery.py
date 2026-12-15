"""Characterization tests for how answers and files are delivered back to each provider."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.router as router_mod
from src.router import Router
from src.services.chat_adapter import ChannelEvent
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.mattermost import MattermostEvent

UUID = "11111111-2222-3333-4444-555555555555"
INFO = InstanceInfo(f"ws://openclaw-gw-{UUID}:18789/ws", DeviceCredentials("d", "p", "k", "t", "g"))


def _event(provider: str) -> MattermostEvent:
    return MattermostEvent(provider=provider, user_id="u1", channel_id="c1", post_id="p1", text="hi", file_ids=[])


def _router() -> Router:
    return Router(AsyncMock(), MagicMock(), AsyncMock())


def _deliver(provider: str, placeholder: str, files: list[str], adapter: AsyncMock) -> None:
    router = _router()
    asyncio.run(
        router._deliver_response(adapter, _event(provider), "root-1", placeholder, "answer", files, MagicMock())
    )


def test_mattermost_edits_placeholder_by_post_id_only():
    adapter = AsyncMock()
    _deliver("mattermost", "ph", [], adapter)
    adapter.update_reply.assert_awaited_once_with("ph", "answer")
    adapter.send_reply.assert_not_called()


def test_other_providers_edit_placeholder_with_channel_id():
    adapter = AsyncMock()
    _deliver("teams", "ph", [], adapter)
    adapter.update_reply.assert_awaited_once_with("ph", "answer", channel_id="c1")


def test_without_placeholder_the_answer_is_posted_in_the_thread():
    adapter = AsyncMock()
    _deliver("slack", "", [], adapter)
    adapter.send_reply.assert_awaited_once_with("c1", "answer", root_id="root-1")
    adapter.update_reply.assert_not_called()


def test_files_with_placeholder_edit_it_then_post_the_files_without_text():
    adapter = AsyncMock()
    _deliver("teams", "ph", ["/configs/x/report.pdf"], adapter)
    adapter.update_reply.assert_awaited_once_with("ph", "answer", channel_id="c1")
    adapter.send_post_with_files.assert_awaited_once_with(
        channel_id="c1", message="", file_ids_or_paths=["/configs/x/report.pdf"], root_id="root-1"
    )


def test_files_without_placeholder_carry_the_answer_text():
    adapter = AsyncMock()
    _deliver("mattermost", "", ["fid-1"], adapter)
    adapter.update_reply.assert_not_called()
    adapter.send_post_with_files.assert_awaited_once_with(
        channel_id="c1", message="answer", file_ids_or_paths=["fid-1"], root_id="root-1"
    )


# ── outbound file mapping ──────────────────────────────────────────────────────


@pytest.fixture()
def host_paths(monkeypatch):
    monkeypatch.setattr(router_mod, "container_path_to_host", lambda p, u: "" if "bad" in p else f"/host/{u}{p}")


def test_non_mattermost_providers_get_host_paths(host_paths):
    files = asyncio.run(_router()._outbound_files(_event("teams"), INFO, ["/a/ok.txt", "/a/bad.txt"]))
    assert files == [f"/host/{UUID}/a/ok.txt"]


def test_mattermost_uploads_and_returns_file_ids(host_paths):
    router = _router()
    router.file_manager = MagicMock()
    router.file_manager.upload_to_mattermost = AsyncMock(side_effect=["fid-1", None])

    files = asyncio.run(router._outbound_files(_event("mattermost"), INFO, ["/a/one.txt", "/a/two.txt"]))

    assert files == ["fid-1"]  # a failed upload is skipped, not fatal


def test_no_media_or_unknown_instance_uuid_yields_no_files(host_paths):
    router = _router()
    assert asyncio.run(router._outbound_files(_event("teams"), INFO, [])) == []
    no_uuid = InstanceInfo("ws://localhost:18789/ws", INFO.credentials)
    assert asyncio.run(router._outbound_files(_event("teams"), no_uuid, ["/a/ok.txt"])) == []


# ── attachments into the message text ──────────────────────────────────────────


def test_attachment_context_is_appended_or_replaces_empty_text(monkeypatch):
    from src.services.file_manager import DownloadedFile

    downloaded = [DownloadedFile("r.pdf", "/h/r.pdf", "/c/r.pdf", 2048, "application/pdf")]
    adapter = AsyncMock()
    adapter.download_attachments = AsyncMock(return_value=downloaded)
    router = _router()

    with_text = ChannelEvent(
        provider="teams",
        user_id="u",
        channel_id="c",
        post_id="p",
        text="see this",
        file_ids=[],
        attachments=[{"id": 1}],
    )
    empty = ChannelEvent(
        provider="teams", user_id="u", channel_id="c", post_id="p", text="  ", file_ids=[], attachments=[{"id": 1}]
    )

    text_a = asyncio.run(router._with_attachments(with_text, adapter, INFO, MagicMock()))
    text_b = asyncio.run(router._with_attachments(empty, adapter, INFO, MagicMock()))

    assert text_a.startswith("see this") and "/c/r.pdf" in text_a
    assert text_b.startswith("User attached file(s) without text.") and "/c/r.pdf" in text_b


@pytest.mark.anyio
async def test_failed_telegram_edit_delivers_final_answer_as_message(monkeypatch):
    import httpx

    from src.services.chat_adapter import ProviderRegistry
    from src.services.telegram import TelegramAdapter

    sent = []

    async def post(url, json):
        if url.endswith("/editMessageText"):
            return httpx.Response(
                400, json={"description": "message to edit not found"}, request=httpx.Request("POST", url)
            )
        if url.endswith("/sendMessage"):
            sent.append(json["text"])
        return httpx.Response(200, json={"result": {"message_id": 1}}, request=httpx.Request("POST", url))

    adapter = TelegramAdapter("test")
    monkeypatch.setattr(adapter._http_client, "post", post)
    registry = ProviderRegistry()
    registry.register(adapter)
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = INFO
    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(return_value=("final text", []))
    try:
        await Router(mapping, ws, providers=registry).handle_event(_event("telegram"))
    finally:
        await adapter.stop()
    assert sent[-1] == "final text"


@pytest.mark.anyio
async def test_telegram_attachment_uses_telegram_and_mapped_uuid(tmp_path, monkeypatch):
    import httpx

    from src.services.chat_adapter import ProviderRegistry
    from src.services.telegram import TelegramAdapter

    monkeypatch.setattr(router_mod.settings, "workspace_base_path", str(tmp_path))
    registry = ProviderRegistry()
    adapter = TelegramAdapter("test", base_url="https://chat.invalid")
    registry.register(adapter)
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = InstanceInfo("ws://gw/ws", INFO.credentials, UUID)
    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(return_value=("done", []))
    router = Router(mapping, ws, mattermost=AsyncMock(), providers=registry)

    def serve(request):
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/example.pdf"}})
        if request.url.path == "/file/bottest/documents/example.pdf":
            return httpx.Response(200, content=b"report")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    await adapter._http_client.aclose()
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    try:
        await router.handle_event(ChannelEvent("42", "room", "", "msg", provider="telegram", file_ids=["tg-123"]))
    finally:
        await adapter.stop()
    assert (tmp_path / UUID / "workspace/downloads/example.pdf").read_bytes() == b"report"
    assert "downloads/example.pdf" in ws.send_message.await_args.kwargs["message"]
