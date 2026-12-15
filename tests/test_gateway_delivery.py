"""Transport-level tests with a scripted WebSocket and no external services."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import settings
from src.services.mapping import DeviceCredentials
from src.services.openclaw_client import OpenClawClient
from src.utils.tasks import drain_background_tasks


class Socket:
    def __init__(self):
        self.protocol = MagicMock()
        self.protocol.state.name = "OPEN"
        self.incoming = asyncio.Queue()
        self.requests = asyncio.Queue()
        self.emit(event="connect.challenge", payload={"nonce": "abc"})

    def emit(self, **frame):
        self.incoming.put_nowait(json.dumps(frame))

    async def send(self, raw):
        request = json.loads(raw)
        if request["method"] == "connect":
            self.emit(type="res", id=request["id"], ok=True)
        else:
            await self.requests.put(request)

    async def recv(self):
        return await self.incoming.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def close(self):
        self.protocol.state.name = "CLOSED"

    async def accept(self, run_id):
        request = await asyncio.wait_for(self.requests.get(), 1)
        self.emit(type="res", id=request["id"], ok=True, payload={"runId": run_id})
        return request["id"]

    def chat(self, run_id, text, seq=1, state="final", **extra):
        self.emit(
            event="chat",
            payload={
                "sessionKey": "agent:main:telegram:chan:room",
                "runId": run_id,
                "state": state,
                "seq": seq,
                "message": {"content": [{"type": "text", "text": text}]},
                **extra,
            },
        )


@pytest.fixture
async def gateway(monkeypatch):
    socket = Socket()
    monkeypatch.setattr("src.services.openclaw_client.websockets.connect", AsyncMock(return_value=socket))
    monkeypatch.setattr(settings, "claw_debounce_ms", 5)
    monkeypatch.setattr("src.services.openclaw_client.RECEIVE_TIMEOUT_SEC", 1.0)
    key = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    outgoing = AsyncMock()
    client = OpenClawClient("ws://unit.invalid/ws", DeviceCredentials("d", "p", key, "dt", "gt"), outgoing)
    await client.connect()
    try:
        yield client, socket, outgoing
    finally:
        await client.close()
        await drain_background_tasks(1)


@pytest.mark.anyio
async def test_old_run_in_same_chat_never_updates_next_answer(gateway, monkeypatch):
    client, socket, outgoing = gateway
    session = "telegram:chan:room"
    with monkeypatch.context() as short:
        short.setattr("src.services.openclaw_client.RECEIVE_TIMEOUT_SEC", 0.05)
        first = asyncio.create_task(client.send_message("first", session, reply_channel="room"))
        old_request = await socket.accept("A")
        assert "Timeout" in (await first)[0]

    stream = AsyncMock()
    second = asyncio.create_task(client.send_message("second", session, on_stream=stream))
    await socket.accept("B")
    socket.emit(type="res", id=old_request, ok=False, error="late failure")
    socket.emit(event="agent", payload={"runId": "A", "stream": "assistant", "data": {"text": "stale partial"}})
    socket.chat("A", "late answer")
    socket.chat("B", "new partial", state="partial")
    socket.chat("B", "correct answer", seq=4)
    socket.chat("B", "early answer", seq=2)
    assert await second == ("correct answer", [])
    stream.assert_awaited_once_with("new partial")
    await drain_background_tasks(1)
    outgoing.assert_awaited_once_with("late answer", "room")


@pytest.mark.anyio
async def test_file_only_answer_does_not_time_out_or_duplicate(gateway):
    client, socket, outgoing = gateway
    send = asyncio.create_task(client.send_message("document", "telegram:chan:room"))
    await socket.accept("file")
    path = "/home/node/.openclaw/workspace/output/invoice.pdf"
    socket.chat("file", f"[invoice]({path})", mediaUrls=[path])
    assert await send == ("", [path])
    socket.chat("file", "duplicate answer")
    await asyncio.sleep(0.02)
    outgoing.assert_not_awaited()


@pytest.mark.anyio
async def test_foreign_sessions_cannot_finish_an_active_request(gateway):
    client, socket, _ = gateway
    send = asyncio.create_task(client.send_message("hello", "telegram:chan:room"))
    await socket.accept("current")
    for session in ("telegram:chan:other", "agent:main:subagent:abc"):
        socket.emit(
            event="agent",
            payload={"sessionKey": session, "runId": "current", "stream": "lifecycle", "data": {"phase": "error"}},
        )
    socket.emit(event="agent", payload={"runId": "current", "stream": "assistant", "data": {"text": "exact 1000"}})
    socket.emit(event="agent", payload={"runId": "current", "stream": "lifecycle", "data": {"phase": "end"}})
    socket.chat("current", "exact 10")
    assert await send == ("exact 1000", [])


@pytest.mark.anyio
async def test_lifecycle_error_belongs_to_correct_run(gateway):
    client, socket, _ = gateway
    send = asyncio.create_task(client.send_message("hello", "telegram:chan:room"))
    await socket.accept("new")
    for run in ("other", "new"):
        socket.emit(
            event="agent", payload={"runId": run, "stream": "lifecycle", "data": {"phase": "error", "error": run}}
        )
    assert await send == ("[LLM error: new]", [])


@pytest.mark.anyio
async def test_finished_cron_job_delivers_once(gateway):
    _, socket, outgoing = gateway
    for action in ("started", "finished", "removed"):
        socket.emit(
            event="cron",
            payload={"jobId": "reminder", "action": action, "summary": "wake up" if action == "finished" else ""},
        )
    await asyncio.sleep(0.02)
    outgoing.assert_awaited_once_with("wake up")


@pytest.mark.anyio
async def test_unidentified_late_final_cannot_answer_next_request_in_same_session(gateway):
    client, socket, _ = gateway
    send = asyncio.create_task(client.send_message("hello", "telegram:chan:room"))
    await socket.accept("active")
    socket.chat("", "unknown previous response", seq=100)
    socket.chat("active", "real answer")
    assert await send == ("real answer", [])


@pytest.mark.anyio
async def test_late_answer_uses_actual_destination_even_when_session_is_custom(gateway, monkeypatch):
    client, socket, outgoing = gateway
    monkeypatch.setattr("src.services.openclaw_client.RECEIVE_TIMEOUT_SEC", 0.05)
    send = asyncio.create_task(client.send_message("work", "custom:chan:unrelated", reply_channel="original"))
    await asyncio.sleep(0)
    if send.done():
        await send
    await socket.accept("late")
    await send
    socket.emit(event="chat", payload={"runId": "late", "state": "final", "text": "late answer", "seq": 5})
    await asyncio.sleep(0.03)
    outgoing.assert_awaited_once_with("late answer", "original")
