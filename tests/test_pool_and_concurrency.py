"""Configurable DB pool/timeouts and a bound on concurrently processed messages."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import Settings, settings
from src.core.database import engine_options
from src.router import Router
from src.services.mapping import DeviceCredentials, InstanceInfo
from src.services.mattermost import MattermostEvent

PG = "postgresql+asyncpg://u:p@db:5432/x"


# ── engine options ─────────────────────────────────────────────────────────────


def test_pool_settings_are_applied(monkeypatch):
    for name, value in {
        "db_pool_size": 20,
        "db_max_overflow": 5,
        "db_pool_timeout_sec": 7,
        "db_pool_recycle_sec": 600,
        "db_pool_pre_ping": False,
    }.items():
        monkeypatch.setattr(settings, name, value)

    opts = engine_options(PG)

    assert (opts["pool_size"], opts["max_overflow"], opts["pool_timeout"], opts["pool_recycle"]) == (20, 5, 7, 600)
    assert opts["pool_pre_ping"] is False


def test_asyncpg_gets_timeouts_and_server_settings(monkeypatch):
    monkeypatch.setattr(settings, "db_statement_timeout_ms", 12_000)
    monkeypatch.setattr(settings, "db_idle_in_transaction_timeout_ms", 20_000)
    monkeypatch.setattr(settings, "db_connect_timeout_sec", 4)
    monkeypatch.setattr(settings, "db_command_timeout_sec", 25)

    args = engine_options(PG)["connect_args"]

    assert args["timeout"] == 4 and args["command_timeout"] == 25
    assert args["server_settings"] == {
        "application_name": "clawmux",
        "statement_timeout": "12000",
        "idle_in_transaction_session_timeout": "20000",
    }


def test_zero_timeouts_are_omitted(monkeypatch):
    monkeypatch.setattr(settings, "db_statement_timeout_ms", 0)
    monkeypatch.setattr(settings, "db_idle_in_transaction_timeout_ms", 0)
    monkeypatch.setattr(settings, "db_command_timeout_sec", 0)

    args = engine_options(PG)["connect_args"]

    assert args["server_settings"] == {"application_name": "clawmux"}
    assert "command_timeout" not in args


def test_pgbouncer_mode_disables_prepared_statement_caches(monkeypatch):
    monkeypatch.setattr(settings, "db_pgbouncer", True)
    args = engine_options(PG)["connect_args"]
    assert args["statement_cache_size"] == 0 and args["prepared_statement_cache_size"] == 0

    monkeypatch.setattr(settings, "db_pgbouncer", False)
    assert "statement_cache_size" not in engine_options(PG)["connect_args"]


def test_non_postgres_urls_get_no_pool_or_driver_options():
    opts = engine_options("sqlite+aiosqlite://")
    assert "pool_size" not in opts and "connect_args" not in opts


def test_defaults_match_the_previous_hard_coded_pool():
    s = Settings()
    assert (s.db_pool_size, s.db_max_overflow) == (5, 10)


# ── bounded concurrency ────────────────────────────────────────────────────────

INFO = InstanceInfo("ws://gw:1/ws", DeviceCredentials("d", "p", "k", "t", "g"))


def _event(i: int) -> MattermostEvent:
    return MattermostEvent(
        provider="mattermost", user_id=f"u{i}", channel_id=f"c{i}", post_id=f"p{i}", text="hi", file_ids=[]
    )


def _run_burst(limit: int, n: int = 6) -> tuple[int, int]:
    settings.max_concurrent_messages = limit
    mapping = AsyncMock()
    mapping.get_instance_by_identity.return_value = INFO
    state = {"now": 0, "peak": 0, "done": 0}
    gate: asyncio.Event | None = None

    async def slow_send(**kwargs):  # noqa: ARG001
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await gate.wait()  # type: ignore[union-attr]
        state["now"] -= 1
        state["done"] += 1
        return "ok", []

    ws = MagicMock()
    ws.get_cached_info.return_value = None
    ws.send_message = AsyncMock(side_effect=slow_send)
    adapter = AsyncMock()
    adapter.send_reply.return_value = "ph"
    router = Router(mapping, ws, adapter)
    router._typing_loop = AsyncMock()

    async def run():
        nonlocal gate
        gate = asyncio.Event()
        tasks = [asyncio.create_task(router.handle_event(_event(i))) for i in range(n)]
        for _ in range(50):
            await asyncio.sleep(0.01)
        peak_while_blocked = state["peak"]
        gate.set()
        await asyncio.gather(*tasks)
        return peak_while_blocked

    peak = asyncio.run(run())
    return peak, state["done"]


@pytest.fixture(autouse=True)
def _restore_limit():
    original = settings.max_concurrent_messages
    yield
    settings.max_concurrent_messages = original


def test_concurrency_is_bounded_and_nothing_is_dropped():
    peak, done = _run_burst(limit=2)
    assert peak == 2
    assert done == 6


def test_zero_means_unlimited():
    peak, done = _run_burst(limit=0)
    assert peak == 6 and done == 6
