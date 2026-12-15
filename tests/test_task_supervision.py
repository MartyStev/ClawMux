"""Adapter listeners must be supervised and in-flight work drained on shutdown."""

import asyncio

import pytest
from structlog.testing import capture_logs

from src.utils import tasks
from src.utils.tasks import drain_background_tasks, fire_and_forget, start_supervised_listeners, supervise_listener


class _Adapter:
    def __init__(self, name: str, failures: int = 0, fatal: bool = False):
        self.name = name
        self.failures = failures
        self.fatal = fatal
        self.calls = 0
        self.started_with = None

    async def start(self, on_message):
        self.calls += 1
        self.started_with = on_message
        if self.fatal or self.calls <= self.failures:
            raise RuntimeError(f"{self.name} login failed")


async def _handler(event):  # noqa: ARG001
    return None


def test_failed_start_is_retried_until_it_succeeds():
    adapter = _Adapter("telegram", failures=2)

    async def run():
        await supervise_listener(adapter.name, lambda: adapter.start(_handler), base_delay=0, max_delay=0)

    asyncio.run(run())
    assert adapter.calls == 3


def test_failures_are_logged_with_adapter_name():
    adapter = _Adapter("slack", failures=1)

    async def run():
        await supervise_listener(adapter.name, lambda: adapter.start(_handler), base_delay=0, max_delay=0)

    with capture_logs() as logs:
        asyncio.run(run())

    failed = [entry for entry in logs if entry["event"] == "adapter_start_failed"]
    assert len(failed) == 1 and failed[0]["adapter"] == "slack" and failed[0]["attempt"] == 1


def test_supervisor_stops_on_cancellation():
    adapter = _Adapter("vk_teams", fatal=True)

    async def run():
        task = asyncio.create_task(
            supervise_listener(adapter.name, lambda: adapter.start(_handler), base_delay=0.01, max_delay=0.01)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert adapter.calls >= 2


def test_one_failing_adapter_does_not_block_the_others():
    broken = _Adapter("slack", fatal=True)
    healthy = _Adapter("telegram")

    async def run():
        started = start_supervised_listeners([broken, healthy], _handler, base_delay=0.01, max_delay=0.01)
        await asyncio.sleep(0.05)
        for t in started:
            t.cancel()
        await asyncio.gather(*started, return_exceptions=True)

    asyncio.run(run())
    assert healthy.calls == 1 and healthy.started_with is _handler
    assert broken.calls >= 2


def test_drain_waits_for_in_flight_background_tasks():
    done: list[str] = []

    async def work():
        await asyncio.sleep(0.05)
        done.append("finished")

    async def run():
        fire_and_forget(work(), name="w")
        await drain_background_tasks(timeout=1.0)

    asyncio.run(run())
    assert done == ["finished"]
    assert tasks._background_tasks == set()


def test_drain_cancels_tasks_that_exceed_the_timeout():
    async def forever():
        await asyncio.sleep(3600)

    async def run():
        t = fire_and_forget(forever(), name="stuck")
        await drain_background_tasks(timeout=0.05)
        return t

    t = asyncio.run(run())
    assert t.cancelled()


@pytest.mark.anyio
async def test_lifespan_drains_outgoing_reply_before_closing_http(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from src.core.config import settings
    from src.main import lifespan

    for provider in ("mattermost", "telegram", "vk_teams", "slack", "teams"):
        monkeypatch.setattr(settings, "enable_" + provider, False)
    monkeypatch.setattr(settings, "enable_bitrix", True)
    monkeypatch.setattr(settings, "strict_security", False)
    monkeypatch.setattr(settings, "bitrix_webhook_url", "https://example.invalid/mock")
    app = FastAPI()

    async def remote(self, request, **kwargs):
        assert not self.is_closed
        return httpx.Response(200, json={"result": 123}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", remote)
    async with lifespan(app):
        adapter = app.state.registry.get("bitrix")

        async def late_reply():
            await asyncio.sleep(0.01)
            return await adapter.send_reply("room", "answer")

        reply = fire_and_forget(late_reply())
    assert reply.result() == "123"
