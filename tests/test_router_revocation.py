"""A cached WS connection must not outlive a revoked or rebound mapping."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.router import Router
from src.services.mapping import DeviceCredentials, InstanceInfo, InstanceNotFoundError
from src.services.mattermost import MattermostEvent


def _info(tag: str) -> InstanceInfo:
    return InstanceInfo(
        instance_url=f"ws://{tag}:18789/ws",
        credentials=DeviceCredentials(
            device_id=f"dev-{tag}",
            public_key_b64="pub",
            private_key_b64="priv",
            device_token="dt",
            gateway_token="gt",
        ),
    )


EVENT = MattermostEvent(
    provider="mattermost", user_id="user-1", channel_id="chan-1", post_id="post-1", text="hi", file_ids=[]
)


@pytest.fixture(autouse=True)
def _no_provisioning(monkeypatch):
    monkeypatch.setattr("src.router.settings.enable_auto_provisioning", False)


def _router(cached: InstanceInfo | None, mapping_result=None, mapping_error=None):
    mapping = AsyncMock()
    if mapping_error is not None:
        mapping.get_instance_by_identity.side_effect = mapping_error
    else:
        mapping.get_instance_by_identity.return_value = mapping_result
    ws_manager = MagicMock()
    ws_manager.get_cached_info.return_value = cached
    ws_manager.close_connection = AsyncMock()
    ws_manager.send_message = AsyncMock(return_value=("ok", []))
    adapter = AsyncMock()
    adapter.send_reply.return_value = "post-1"
    router = Router(mapping, ws_manager, adapter)
    router._typing_loop = AsyncMock()
    return router, ws_manager, adapter


def test_revoked_user_loses_cached_connection_and_is_not_routed():
    router, ws, adapter = _router(_info("a"), mapping_error=InstanceNotFoundError("mattermost:user-1"))

    asyncio.run(router.handle_event(EVENT))

    ws.close_connection.assert_awaited_once_with("mattermost:user-1")
    ws.send_message.assert_not_called()
    assert "No OpenClaw instance" in adapter.send_reply.call_args.args[1]


def test_rebound_user_is_routed_to_new_instance():
    router, ws, _ = _router(_info("old"), mapping_result=_info("new"))

    asyncio.run(router.handle_event(EVENT))

    ws.close_connection.assert_awaited_once_with("mattermost:user-1")
    assert ws.send_message.call_args.kwargs["info"] == _info("new")


def test_unchanged_mapping_keeps_connection():
    router, ws, _ = _router(_info("a"), mapping_result=_info("a"))

    asyncio.run(router.handle_event(EVENT))

    ws.close_connection.assert_not_called()
    assert ws.send_message.call_args.kwargs["info"] == _info("a")


def test_mapping_backend_outage_cannot_authorize_cached_connection():
    router, ws, _ = _router(_info("a"), mapping_error=OSError("db down"))

    with pytest.raises(OSError):
        asyncio.run(router.handle_event(EVENT))

    ws.close_connection.assert_not_called()
    ws.send_message.assert_not_called()
