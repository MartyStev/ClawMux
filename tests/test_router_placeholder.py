"""The 'thinking' placeholder must never be left behind after an empty answer or an error."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.router import Router
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.mattermost import MattermostEvent

INFO = InstanceInfo("ws://gw:1/ws", DeviceCredentials("d", "p", "k", "t", "g"))
EVENT = MattermostEvent(provider="mattermost", user_id="u1", channel_id="c1", post_id="p1", text="hi", file_ids=[])


@pytest.fixture(autouse=True)
def _no_provisioning(monkeypatch):
    monkeypatch.setattr("src.router.settings.enable_auto_provisioning", False)


def _run(send_result=None, send_error: Exception | None = None, edit_error: Exception | None = None):
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = INFO
    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(return_value=send_result, side_effect=send_error)
    adapter = AsyncMock()
    adapter.send_reply.return_value = "placeholder-1"
    adapter.update_reply.side_effect = edit_error
    router = Router(mapping, ws, adapter)
    router._typing_loop = AsyncMock()
    asyncio.run(router.handle_event(EVENT))
    return adapter


def test_empty_response_replaces_the_placeholder():
    adapter = _run(send_result=("", []))
    adapter.update_reply.assert_awaited_once()
    assert adapter.update_reply.call_args.args[0] == "placeholder-1"
    assert "no response" in adapter.update_reply.call_args.args[1].lower()


def test_error_replaces_the_placeholder_instead_of_posting_a_second_message():
    adapter = _run(send_error=RuntimeError("boom"))
    adapter.update_reply.assert_awaited_once()
    assert adapter.update_reply.call_args.args[0] == "placeholder-1"
    assert "error occurred" in adapter.update_reply.call_args.args[1].lower()
    # only the placeholder itself was posted
    assert adapter.send_reply.await_count == 1


def test_if_the_placeholder_cannot_be_edited_the_error_is_posted_instead():
    adapter = _run(send_error=RuntimeError("boom"), edit_error=RuntimeError("edit failed"))
    assert adapter.send_reply.await_count == 2
    assert "error occurred" in adapter.send_reply.call_args.args[1].lower()


def test_error_without_a_placeholder_is_posted_normally():
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = INFO
    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(side_effect=RuntimeError("boom"))
    adapter = AsyncMock()
    adapter.send_reply.side_effect = [RuntimeError("cannot post placeholder"), None]
    router = Router(mapping, ws, adapter)
    router._typing_loop = AsyncMock()

    asyncio.run(router.handle_event(EVENT))

    adapter.update_reply.assert_not_called()
    assert "error occurred" in adapter.send_reply.call_args.args[1].lower()


def test_delivery_failure_after_the_answer_was_shown_does_not_overwrite_it(monkeypatch):
    import src.router as router_mod

    monkeypatch.setattr(router_mod, "container_path_to_host", lambda p, u: f"/host{p}")
    uuid = "11111111-2222-3333-4444-555555555555"
    info = InstanceInfo(f"ws://openclaw-gw-{uuid}:18789/ws", INFO.credentials)
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = info
    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(return_value=("the answer", ["/a/report.pdf"]))
    adapter = AsyncMock()
    adapter.send_reply.return_value = "placeholder-1"
    adapter.send_post_with_files.side_effect = RuntimeError("upload failed")
    router = Router(mapping, ws, adapter)
    router._typing_loop = AsyncMock()
    router.file_manager = MagicMock()
    router.file_manager.upload_to_mattermost = AsyncMock(return_value="fid-1")

    asyncio.run(router.handle_event(EVENT))

    # the placeholder now holds the answer and is edited exactly once (never turned into the error)
    adapter.update_reply.assert_awaited_once()
    assert adapter.update_reply.call_args.args[1] == "the answer"
    assert "error occurred" in adapter.send_reply.call_args.args[1].lower()
