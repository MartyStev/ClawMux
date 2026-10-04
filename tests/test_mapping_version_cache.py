"""Mapping lookups must not hit the DB for the cache version on every call."""

import asyncio

import pytest

import src.services.mapping as mapping_module
from src.core.config import settings
from src.services.mapping import DeviceCredentials, MappingStorage

pytest.importorskip("aiosqlite")

U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"


def _creds(tag: str) -> DeviceCredentials:
    return DeviceCredentials(f"dev-{tag}", "p", "k", "t", "g")


def _bind(storage, user, uuid, tag):
    return storage.bind_user_instance("telegram", user, uuid, f"ws://gw-{tag}:1/ws", _creds(tag))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def counted(monkeypatch):
    """Counts how often the version row is read from the DB."""
    calls = {"n": 0}
    real = MappingStorage._cache_version

    async def counting(self, session):
        calls["n"] += 1
        return await real(self, session)

    monkeypatch.setattr(MappingStorage, "_cache_version", counting)
    return calls


def _storage(clock: Clock) -> MappingStorage:
    storage = MappingStorage()
    storage._clock = clock
    return storage


def test_cached_lookups_read_the_version_once_per_ttl(sqlite_db, monkeypatch, counted):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 5.0)
    clock = Clock()
    storage = _storage(clock)

    async def run():
        await _bind(storage, "u1", U1, "a")
        await storage.get_instance_by_identity("telegram", "u1")  # prime
        counted["n"] = 0
        for _ in range(20):
            await storage.get_instance_by_identity("telegram", "u1")
        within_ttl = counted["n"]
        clock.now += 6
        await storage.get_instance_by_identity("telegram", "u1")
        return within_ttl, counted["n"]

    within_ttl, after_expiry = asyncio.run(run())
    assert within_ttl == 0
    assert after_expiry == 1


def test_cache_hit_opens_no_database_session(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 5.0)
    storage = _storage(Clock())

    async def run():
        await _bind(storage, "u1", U1, "a")
        await storage.get_instance_by_identity("telegram", "u1")
        sessions = {"n": 0}
        real = mapping_module.async_session_factory

        def counting():
            sessions["n"] += 1
            return real()

        monkeypatch.setattr(mapping_module, "async_session_factory", counting)
        await storage.get_instance_by_identity("telegram", "u1")
        return sessions["n"]

    assert asyncio.run(run()) == 0


def test_zero_ttl_checks_the_version_on_every_lookup(sqlite_db, monkeypatch, counted):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 0.0)
    storage = _storage(Clock())

    async def run():
        await _bind(storage, "u1", U1, "a")
        await storage.get_instance_by_identity("telegram", "u1")
        counted["n"] = 0
        for _ in range(5):
            await storage.get_instance_by_identity("telegram", "u1")
        return counted["n"]

    assert asyncio.run(run()) == 5


def test_other_replica_change_becomes_visible_after_the_ttl(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 5.0)
    clock = Clock()
    s1, s2 = _storage(clock), _storage(clock)

    async def run():
        await _bind(s1, "u1", U1, "A")
        first = await s2.get_instance_by_identity("telegram", "u1")
        await _bind(s1, "u1", U2, "B")  # another replica reassigns the user
        within_ttl = await s2.get_instance_by_identity("telegram", "u1")
        clock.now += 6
        after_ttl = await s2.get_instance_by_identity("telegram", "u1")
        return first, within_ttl, after_ttl

    first, within_ttl, after_ttl = asyncio.run(run())
    assert first.credentials.device_id == "dev-A"
    assert within_ttl.credentials.device_id == "dev-A"  # documented staleness bound
    assert after_ttl.credentials.device_id == "dev-B"


def test_local_bind_is_visible_immediately(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 600.0)
    storage = _storage(Clock())

    async def run():
        await _bind(storage, "u1", U1, "A")
        await storage.get_instance_by_identity("telegram", "u1")
        await _bind(storage, "u1", U2, "B")
        return await storage.get_instance_by_identity("telegram", "u1")

    assert asyncio.run(run()).credentials.device_id == "dev-B"


def test_reload_cache_version_forces_a_fresh_read(sqlite_db, monkeypatch, counted):
    monkeypatch.setattr(settings, "mapping_version_ttl_sec", 600.0)
    storage = _storage(Clock())

    async def run():
        await _bind(storage, "u1", U1, "A")
        await storage.get_instance_by_identity("telegram", "u1")
        counted["n"] = 0
        await storage.reload_cache_version()
        return counted["n"]

    assert asyncio.run(run()) == 1


def test_cache_evicts_least_recently_used_instead_of_clearing(monkeypatch):
    monkeypatch.setattr(mapping_module, "_MAX_CACHE_ENTRIES", 3)
    storage = MappingStorage()
    cache = storage._identity_cache

    for i in range(3):
        storage._cache_put(cache, ("p", f"u{i}"), 1, f"v{i}")
    assert storage._cache_get(cache, ("p", "u0"), 1) == "v0"  # touch u0, so u1 is now the oldest
    storage._cache_put(cache, ("p", "u3"), 1, "v3")

    assert ("p", "u1") not in cache
    assert {("p", "u0"), ("p", "u2"), ("p", "u3")} <= set(cache)
