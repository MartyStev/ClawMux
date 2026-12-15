"""Guardian reconnects, idle cleanup and locking in WSConnectionManager."""

import asyncio
import time

import pytest
from structlog.testing import capture_logs

import src.services.ws_manager as wsm
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.openclaw_client import OpenClawConnectionError
from src.services.ws_manager import WSConnectionManager

INFO = InstanceInfo("ws://x:1/ws", DeviceCredentials("d", "p", "k", "t", "g"))


class FakeClient:
    """Stands in for OpenClawClient; behaviour is steered through class attributes."""

    created: list["FakeClient"] = []
    connect_gate: asyncio.Event | None = None
    connect_failures = 0
    send_delay = 0.0

    def __init__(self, instance_url, credentials, on_proactive):  # noqa: ARG002
        self.connected = False
        self.closed = False
        self.listen_error: BaseException | None = None
        self._dropped = asyncio.Event()
        FakeClient.created.append(self)

    @property
    def is_connected(self) -> bool:
        return self.connected and not self._dropped.is_set()

    async def connect(self):
        if FakeClient.connect_gate is not None:
            await FakeClient.connect_gate.wait()
        if FakeClient.connect_failures > 0:
            FakeClient.connect_failures -= 1
            raise OpenClawConnectionError("down")
        self.connected = True

    async def close(self):
        self.closed = True
        self._dropped.set()

    def drop(self, error: BaseException | None = None):
        self.listen_error = error
        self._dropped.set()

    async def wait_closed(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._dropped.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def send_message(self, message, **kwargs):  # noqa: ARG002
        await asyncio.sleep(FakeClient.send_delay)
        return "ok", []


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    FakeClient.created = []
    FakeClient.connect_gate = None
    FakeClient.connect_failures = 0
    FakeClient.send_delay = 0.0
    monkeypatch.setattr(wsm, "OpenClawClient", FakeClient)
    monkeypatch.setattr(wsm, "_GUARDIAN_POLL_SEC", 0.01)
    monkeypatch.setattr(wsm, "_GUARDIAN_PAUSE_SEC", 0.0)
    monkeypatch.setattr(wsm, "_GUARDIAN_BACKOFF_BASE_SEC", 1.0)
    monkeypatch.setattr(wsm.settings, "ws_reconnect_max_retries", 1)
    monkeypatch.setattr(wsm.settings, "ws_reconnect_base_delay_sec", 0.0)


async def _settle(cond, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


# ── Guardian ───────────────────────────────────────────────────────────────────


def test_guardian_reconnects_and_logs_why_the_listener_died():
    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", INFO)
        first = FakeClient.created[0]
        with capture_logs() as logs:
            first.drop(RuntimeError("socket reset"))
            await _settle(lambda: len(FakeClient.created) == 2 and mgr._clients["u"] is FakeClient.created[1])
        await mgr.close_all()
        return first, logs

    first, logs = asyncio.run(run())
    assert first.closed
    detected = [entry for entry in logs if entry["event"] == "guardian_detected_disconnect"]
    assert "socket reset" in str(detected[0]["error"])


def test_guardian_backoff_grows_and_is_capped(monkeypatch):
    delays: list[float] = []

    async def fake_sleep(self, delay):  # noqa: ARG001
        delays.append(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(WSConnectionManager, "_sleep", fake_sleep)
    monkeypatch.setattr(wsm, "_GUARDIAN_BACKOFF_MAX_SEC", 4.0)

    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", INFO)
        FakeClient.connect_failures = 1000
        FakeClient.created[0].drop()
        await _settle(lambda: len([d for d in delays if d > 0]) >= 5)
        await mgr.close_all()

    asyncio.run(run())
    backoffs = [d for d in delays if d > 0][:5]
    assert backoffs[0] < backoffs[1] < backoffs[2]
    assert max(backoffs) <= 4.0 * 1.11


def test_close_during_reconnect_does_not_leak_a_connection():
    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", INFO)
        FakeClient.connect_gate = asyncio.Event()  # reconnect will hang in connect()
        FakeClient.created[0].drop()
        await _settle(lambda: len(FakeClient.created) == 2)
        await mgr.close_connection("u")
        await mgr.close_all()
        return mgr

    mgr = asyncio.run(run())
    assert FakeClient.created[1].closed
    assert "u" not in mgr._clients


# ── Idle cleanup & locks ───────────────────────────────────────────────────────


def test_idle_cleanup_skips_connection_with_send_in_flight(monkeypatch):
    monkeypatch.setattr(wsm.settings, "ws_idle_timeout_sec", 1)

    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", INFO)
        mgr._last_active["u"] = time.time() - 3600
        async with mgr._get_send_lock("u"):
            await mgr._close_idle_connections()
            kept = "u" in mgr._clients
        await mgr._close_idle_connections()
        gone = "u" not in mgr._clients
        await mgr.close_all()
        return kept, gone

    assert asyncio.run(run()) == (True, True)


def test_last_active_is_refreshed_when_a_long_send_finishes():
    FakeClient.send_delay = 0.15

    async def run():
        mgr = WSConnectionManager()
        started = time.time()
        await mgr.send_message("u", INFO, "hi")
        stamp = mgr._last_active["u"]
        await mgr.close_all()
        return started, stamp

    started, stamp = asyncio.run(run())
    assert stamp >= started + 0.15


def test_close_connection_keeps_send_lock_identity():
    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", INFO)
        lock = mgr._get_send_lock("u")
        async with lock:
            await mgr.close_connection("u")
        same = mgr._get_send_lock("u") is lock
        await mgr.close_all()
        return same

    assert asyncio.run(run()) is True


# ── instance_url re-validation at connect time ─────────────────────────────────


def test_connect_refuses_instance_url_outside_the_host_allowlist(monkeypatch):
    # A row edited in the DB must not make us send device/gateway tokens to an arbitrary host.
    monkeypatch.setattr(wsm.settings, "provisioning_allowed_instance_hosts", "openclaw-gw")
    evil = InstanceInfo("ws://attacker.example:1/ws", INFO.credentials)

    async def run():
        mgr = WSConnectionManager()
        with pytest.raises(OpenClawConnectionError):
            await mgr.get_or_create("u", evil)
        await mgr.close_all()

    asyncio.run(run())
    assert FakeClient.created == []


def test_connect_allows_a_listed_instance_host(monkeypatch):
    monkeypatch.setattr(wsm.settings, "provisioning_allowed_instance_hosts", "openclaw-gw")
    ok = InstanceInfo("ws://openclaw-gw:18789/ws", INFO.credentials)

    async def run():
        mgr = WSConnectionManager()
        await mgr.get_or_create("u", ok)
        await mgr.close_all()

    asyncio.run(run())
    assert len(FakeClient.created) == 1


def test_strict_mode_requires_an_instance_host_allowlist(monkeypatch):
    monkeypatch.setattr(wsm.settings, "provisioning_allowed_instance_hosts", "")
    monkeypatch.setattr(wsm.settings, "strict_security", True)

    async def run():
        mgr = WSConnectionManager()
        with pytest.raises(OpenClawConnectionError):
            await mgr.get_or_create("u", INFO)
        await mgr.close_all()

    asyncio.run(run())


@pytest.mark.anyio
async def test_real_mapping_rechecked_after_wait_and_before_guardian_reconnect(sqlite_db):
    from src.services.mapping import InstanceNotFoundError, MappingStorage

    storage = MappingStorage()
    first = await storage.bind_user_instance(
        "telegram", "u", "11111111-2222-3333-4444-555555555555", "ws://x/ws", INFO.credentials
    )
    manager = WSConnectionManager(mapping=storage)
    try:
        await manager.send_message("telegram:u", first, "first")
        await MappingStorage().bind_user_instance(
            "telegram", "u", "22222222-2222-3333-4444-555555555555", "ws://y/ws", INFO.credentials
        )
        with pytest.raises(InstanceNotFoundError):
            await manager.send_message("telegram:u", first, "stale")
        FakeClient.created[0].drop()
        await _settle(lambda: manager.active_count == 0)
        assert len(FakeClient.created) == 1
    finally:
        await manager.close_all()
