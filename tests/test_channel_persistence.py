"""remember_channel: one atomic upsert, and no DB write per message when the channel is unchanged."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, update

from src.core.models import UserChannel
from src.router import Router
from src.services.mapping import MappingStorage

pytest.importorskip("aiosqlite")

OLD = datetime(2020, 1, 1, tzinfo=UTC)


async def _row(factory):
    async with factory() as s:
        return (await s.execute(select(UserChannel.channel_id, UserChannel.updated_at))).one()


def test_first_call_inserts_and_channel_change_updates(sqlite_db):
    storage = MappingStorage()

    async def run():
        await storage.remember_channel("telegram", "u1", "chat-1")
        first = await _row(sqlite_db)
        await storage.remember_channel("telegram", "u1", "chat-2")
        return first.channel_id, (await _row(sqlite_db)).channel_id

    assert asyncio.run(run()) == ("chat-1", "chat-2")


def test_unchanged_channel_does_not_touch_the_row(sqlite_db):
    storage = MappingStorage()

    async def run():
        await storage.remember_channel("telegram", "u1", "chat-1")
        async with sqlite_db() as s, s.begin():
            await s.execute(update(UserChannel).values(updated_at=OLD))
        await storage.remember_channel("telegram", "u1", "chat-1")  # same value: must be a no-op
        unchanged = (await _row(sqlite_db)).updated_at
        await storage.remember_channel("telegram", "u1", "chat-9")
        changed = (await _row(sqlite_db)).updated_at
        return unchanged, changed

    unchanged, changed = asyncio.run(run())
    assert unchanged.replace(tzinfo=UTC) == OLD
    assert changed.replace(tzinfo=UTC) != OLD


def test_concurrent_first_messages_from_one_identity_do_not_conflict(sqlite_db):
    storage = MappingStorage()

    async def run():
        results = await asyncio.gather(
            *(storage.remember_channel("telegram", "u1", f"chat-{i}") for i in range(8)), return_exceptions=True
        )
        async with sqlite_db() as s:
            return results, await s.scalar(select(func.count()).select_from(UserChannel))

    results, rows = asyncio.run(run())
    assert [r for r in results if isinstance(r, Exception)] == []
    assert rows == 1


def _router() -> tuple[Router, AsyncMock]:
    mapping = AsyncMock()
    return Router(mapping, MagicMock(), AsyncMock()), mapping


def test_router_persists_a_channel_once_not_on_every_message():
    router, mapping = _router()

    async def run():
        for _ in range(5):
            await router._remember_channel("telegram:u1", "telegram", "u1", "chat-1")

    asyncio.run(run())
    assert mapping.remember_channel.await_count == 1


def test_router_persists_again_when_the_channel_changes():
    router, mapping = _router()

    async def run():
        await router._remember_channel("telegram:u1", "telegram", "u1", "chat-1")
        await router._remember_channel("telegram:u1", "telegram", "u1", "chat-2")
        await router._remember_channel("telegram:u2", "telegram", "u2", "chat-1")

    asyncio.run(run())
    assert mapping.remember_channel.await_count == 3


def test_router_retries_persisting_after_a_db_failure_and_still_routes():
    router, mapping = _router()
    mapping.remember_channel.side_effect = [RuntimeError("db down"), None]

    async def run():
        await router._remember_channel("telegram:u1", "telegram", "u1", "chat-1")  # fails, swallowed
        local = router._user_channels["telegram:u1"]
        await router._remember_channel("telegram:u1", "telegram", "u1", "chat-1")  # retried
        await router._remember_channel("telegram:u1", "telegram", "u1", "chat-1")  # now skipped
        return local

    assert asyncio.run(run()) == "chat-1"
    assert mapping.remember_channel.await_count == 2
