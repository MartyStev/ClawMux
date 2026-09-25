"""
Tests for review-round-2 item 2: persistent polling cursors.

Guarantees:
  - PollCursorStore.load/save roundtrip; monotonic (never rewinds).
  - DB failures degrade to in-memory behaviour, polling keeps running.
  - Telegram/VK adapters resume from the stored cursor on start().
"""

import asyncio

import httpx
import pytest

from src.services.poll_cursor import PollCursorStore

# ── store unit tests (real SQLite via conftest) ────────────────────


def test_save_then_load_roundtrip(sqlite_db):
    store = PollCursorStore("telegram")
    asyncio.run(store.save(42))
    assert asyncio.run(store.load()) == 42


def test_cursor_is_monotonic(sqlite_db):
    store = PollCursorStore("telegram")
    asyncio.run(store.save(100))
    asyncio.run(store.save(50))  # stale write must be ignored
    assert asyncio.run(store.load()) == 100
    asyncio.run(store.save(150))
    assert asyncio.run(store.load()) == 150


def test_providers_are_isolated(sqlite_db):
    asyncio.run(PollCursorStore("telegram").save(7))
    assert asyncio.run(PollCursorStore("vk_teams").load()) == 0


def test_load_returns_zero_without_row(sqlite_db):
    assert asyncio.run(PollCursorStore("nope").load()) == 0


# ── failure degradation ────────────────────────────────────────────


def test_load_and_save_swallow_db_errors(monkeypatch):
    class _Broken:
        def __call__(self):
            raise RuntimeError("db down")

    import src.services.poll_cursor as mod

    monkeypatch.setattr(mod, "async_session_factory", _Broken())
    store = PollCursorStore("telegram")
    assert asyncio.run(store.load()) == 0  # no raise
    asyncio.run(store.save(5))  # no raise


# ── adapter resume behaviour (fake cursor store) ───────────────────


class _RecordingStore:
    def __init__(self, stored: int = 0) -> None:
        self.stored = stored
        self.saved: list[int] = []

    async def load(self) -> int:
        return self.stored

    async def save(self, cursor: int) -> None:
        self.saved.append(cursor)


def _client_that_fails():
    """Async stub raising immediately, so start() aborts without real DNS."""

    async def _boom(*args, **kwargs):
        raise httpx.ConnectError("network disabled in test")

    return _boom


def test_telegram_start_resumes_from_stored_cursor():
    from src.services.telegram import TelegramAdapter

    adapter = TelegramAdapter(bot_token="t", base_url="https://example.invalid", cursor_store=_RecordingStore(1234))
    # Load happens before the getMe network call, so abort start() right after
    # getMe fails; the cursor must already be applied.
    adapter._http_client.get = _client_that_fails()  # type: ignore[method-assign]
    with pytest.raises(httpx.ConnectError):
        asyncio.run(adapter.start(on_message=lambda e: asyncio.sleep(0)))
    assert adapter._last_update_id == 1234


def test_vk_start_resumes_from_stored_cursor():
    from src.services.vk_teams import VkTeamsAdapter

    adapter = VkTeamsAdapter(bot_token="t", api_url="https://example.invalid", cursor_store=_RecordingStore(99))
    adapter._http_client.get = _client_that_fails()  # type: ignore[method-assign]
    with pytest.raises(httpx.ConnectError):
        asyncio.run(adapter.start(on_message=lambda e: asyncio.sleep(0)))
    assert adapter._last_event_id == 99


def test_telegram_poll_loop_saves_advanced_cursor():
    """Drive one successful getUpdates batch and assert the cursor is persisted."""
    from src.services import telegram as tg_mod

    adapter = tg_mod.TelegramAdapter(
        bot_token="t",
        base_url="https://example.invalid",
        cursor_store=_RecordingStore(10),
    )
    adapter._running = True

    seen = {}
    calls = {"n": 0}

    async def _fake_get(url, params=None, timeout=None):
        seen.setdefault("params", params)  # keep the first request
        calls["n"] += 1
        if calls["n"] >= 2:
            adapter._running = False  # stop cleanly after one empty batch

        class _Resp:
            status_code = 200

            def json(self):
                if calls["n"] == 1:
                    return {"ok": True, "result": [{"update_id": 77}]}
                return {"ok": True, "result": []}

        return _Resp()

    adapter._http_client.get = _fake_get  # type: ignore[method-assign]
    adapter._on_message = None  # no dispatch; we only care about cursor advance
    # start() normally loads the cursor; the test enters _poll_loop directly.
    adapter._last_update_id = asyncio.run(adapter._cursor_store.load())

    async def _run():
        # The fake never suspends on real I/O, so the loop runs to completion
        # within this await; it exits when _running is cleared above.
        await asyncio.wait_for(adapter._poll_loop(), timeout=5)

    asyncio.run(_run())
    assert seen["params"]["offset"] == 11  # stored + 1
    assert adapter._last_update_id == 77
    assert adapter._cursor_store.saved == [77]  # type: ignore[union-attr]


def test_vk_poll_loop_ignores_out_of_order_ids():
    from src.services import vk_teams as vk_mod

    adapter = vk_mod.VkTeamsAdapter(
        bot_token="t",
        api_url="https://example.invalid",
        cursor_store=_RecordingStore(50),
    )
    adapter._running = True

    seen = {}
    calls = {"n": 0}

    async def _fake_get(url, params=None, timeout=None):
        seen.setdefault("params", params)  # keep the first request
        calls["n"] += 1
        if calls["n"] >= 2:
            adapter._running = False  # stop cleanly after one empty batch

        class _Resp:
            status_code = 200

            def json(self):
                if calls["n"] > 1:
                    return {"ok": True, "events": []}
                # A late/duplicate event (id 40) followed by a real new one (id 60)
                return {"ok": True, "events": [{"eventId": 40, "type": "message"}, {"eventId": 60, "type": "message"}]}

        return _Resp()

    adapter._http_client.get = _fake_get  # type: ignore[method-assign]
    adapter._on_message = None
    adapter._last_event_id = asyncio.run(adapter._cursor_store.load())

    async def _run():
        await asyncio.wait_for(adapter._poll_loop(), timeout=5)

    asyncio.run(_run())
    assert seen["params"]["lastEventId"] == 50  # resumed from store
    assert adapter._last_event_id == 60  # never rewound to 40
    assert adapter._cursor_store.saved == [60]  # type: ignore[union-attr]
