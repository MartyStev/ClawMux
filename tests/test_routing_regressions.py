"""Regression cases for multi-provider delivery and session isolation."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from cachetools import TTLCache

from src.api.teams import teams_webhook_messages
from src.router import Router
from src.services.chat_adapter import ChannelEvent, ProviderRegistry
from src.services.dify_client import DifyClient
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.openclaw_client import OpenClawClient
from src.services.ws_manager import WSConnectionManager
from src.utils.claw_aggregator import ClawAggregator, ClawMessage


def instance(tag):
    return InstanceInfo(f"ws://{tag}.invalid/ws", DeviceCredentials("device", "pub", "priv", "dev", "gw"))


def adapter(name):
    item = MagicMock()
    item.name = name
    item.send_reply = AsyncMock(return_value="post")
    item.update_reply = AsyncMock()
    item.get_or_create_dm_channel = AsyncMock(return_value="dm")
    return item


@pytest.mark.anyio
async def test_trigger_switches_to_new_instance():
    manager = WSConnectionManager()
    identity = "mattermost:u"
    old = MagicMock(is_connected=True, close=AsyncMock(), send_message=AsyncMock(return_value=("old", [])))
    new = MagicMock(is_connected=True, close=AsyncMock(), send_message=AsyncMock(return_value=("new", [])))
    manager._clients[identity] = old
    manager._user_info[identity] = instance("old")
    mapping = AsyncMock()
    mapping.get_channel.return_value = "room"
    mapping.get_instance_by_identity.return_value = instance("new")
    router = Router(mapping, manager, adapter("mattermost"))
    with (
        patch("src.services.ws_manager.OpenClawClient", return_value=new),
        patch("src.services.ws_manager.validate_instance_url"),
        patch.object(manager, "_connect_with_retry", new_callable=AsyncMock),
        patch.object(manager, "_start_guardian"),
    ):
        await router.trigger_message("u", instance("new"), "task")
    old.send_message.assert_not_awaited()
    new.send_message.assert_awaited_once()


@pytest.mark.anyio
async def test_late_answer_cannot_complete_another_session():
    info = instance("mock")
    client = OpenClawClient(info.instance_url, info.credentials)
    client._connected = True
    client._listen_task = asyncio.current_task()
    client._ws = MagicMock()
    client._ws.protocol.state.name = "OPEN"
    sent = asyncio.Event()
    client._ws.send = AsyncMock(side_effect=lambda _: sent.set())
    client._aggregator.debounce_ms = 1
    with patch("src.services.openclaw_client.RECEIVE_TIMEOUT_SEC", 0.02):
        timeout, _ = await client.send_message("first", session_key="telegram:chan:A")
        assert "Timeout" in timeout
    sent.clear()
    pending = asyncio.create_task(client.send_message("second", session_key="telegram:chan:B"))
    try:
        await asyncio.wait_for(sent.wait(), timeout=1)
        await client._dispatch(
            {
                "event": "chat",
                "payload": {
                    "sessionKey": "telegram:chan:A",
                    "state": "final",
                    "runId": "old",
                    "text": "answer for A",
                    "seq": 7,
                },
            }
        )
        await asyncio.sleep(0.05)
        assert not pending.done(), "Answer from session A resolved the request in session B"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        client._aggregator.cancel_all()


@pytest.mark.anyio
async def test_dify_conversations_are_separate_by_provider():
    router = Router(AsyncMock(), MagicMock())
    router._dify = DifyClient("https://mock.invalid", "fake")
    stream = AsyncMock(side_effect=[("answer", "conversation-A"), ("answer", "conversation-B")])
    with (
        patch("src.services.dify_client._conversation_cache", TTLCache(maxsize=10, ttl=60)),
        patch.object(router._dify, "_stream_chat", stream),
    ):
        for provider in ("telegram", "bitrix"):
            event = ChannelEvent("42", "room", "question", "post", provider=provider)
            await router._handle_dify_fallback(event, structlog.get_logger(), adapter(provider))
    first, second = [call.args[0] for call in stream.await_args_list]
    assert second["conversation_id"] == ""
    assert first["user"] != second["user"]


@pytest.mark.anyio
async def test_openclaw_notification_uses_original_provider():
    manager = WSConnectionManager()
    registry = ProviderRegistry()
    telegram = adapter("telegram")
    registry.register(telegram)
    mapping = AsyncMock()
    mapping.get_channel.return_value = "room"
    router = Router(mapping, manager, providers=registry)
    manager.set_proactive_handler(router.handle_proactive)
    await manager._make_proactive_cb("telegram:42")("reminder")
    telegram.send_reply.assert_awaited_once_with("room", "reminder")


@pytest.mark.anyio
async def test_repeated_notification_keeps_same_channel():
    mapping = AsyncMock()
    mapping.get_channel.return_value = "room"
    router = Router(mapping, MagicMock(), adapter("mattermost"))
    channels = [await router.get_or_create_channel("mattermost:u", "u") for _ in range(2)]
    assert channels == ["room", "room"]


@pytest.mark.anyio
async def test_latest_channel_survives_two_replicas():
    mapping = AsyncMock()
    first, second = (Router(mapping, MagicMock()) for _ in range(2))
    for replica, channel in [(first, "X"), (second, "Y"), (first, "X")]:
        await replica._remember_channel("telegram:42", "telegram", "42", channel)
    assert mapping.remember_channel.await_args.args[-1] == "X"


@pytest.mark.anyio
async def test_teams_file_without_caption_is_dispatched():
    req = MagicMock()
    handler = req.app.state.router.handle_event = AsyncMock()
    req.json = AsyncMock(
        return_value={
            "type": "message",
            "from": {"id": "u"},
            "conversation": {"id": "c"},
            "serviceUrl": "https://smba.trafficmanager.net/emea/",
            "attachments": [{"contentType": "reference", "name": "a.pdf", "contentUrl": "https://mock.invalid/a.pdf"}],
        }
    )
    with patch("src.api.teams.verify_inbound_token"), patch("src.api.teams.is_allowed_service_url", return_value=True):
        response = await teams_webhook_messages(req)
        await asyncio.sleep(0)
    assert response.status_code == 200
    handler.assert_awaited_once()
    assert handler.await_args.args[0].attachments


def test_file_only_final_is_useful():
    msg = ClawMessage("r", 1, "", "final", 0, ["/home/node/.openclaw/workspace/output/a.pdf"])
    assert ClawAggregator()._select_best([msg]) is msg
