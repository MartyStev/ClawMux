"""Migrations against a real Postgres: upgrade, no model/DB drift, downgrade, re-upgrade.

Skipped unless TEST_POSTGRES_URL points at a throwaway database, e.g.
  docker run --rm -d -e POSTGRES_USER=router -e POSTGRES_PASSWORD=router -e POSTGRES_DB=ws_router -p 55432:5432 postgres:16-alpine
  TEST_POSTGRES_URL=postgresql+asyncpg://router:router@localhost:55432/ws_router pytest tests/test_migrations_postgres.py
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command

URL = os.getenv("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set")


@pytest.fixture()
def alembic_cfg(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL or "")
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    yield cfg
    command.downgrade(cfg, "base")


def test_upgrade_matches_models_and_is_reversible(alembic_cfg):
    command.upgrade(alembic_cfg, "head")
    command.check(alembic_cfg)  # raises CommandError when models and DB drift apart

    command.downgrade(alembic_cfg, "003")
    command.upgrade(alembic_cfg, "head")
    command.check(alembic_cfg)


def test_replicas_migrating_at_the_same_time_do_not_race(alembic_cfg):
    # Separate processes, like replicas starting together (alembic's `context` is not thread-safe).
    root = Path(__file__).resolve().parent.parent
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root,
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(4)
    ]
    outputs = [(p.communicate(timeout=120)[0], p.returncode) for p in procs]

    failed = [out for out, code in outputs if code != 0]
    assert not failed, failed[0][-1500:]
    command.check(alembic_cfg)


def test_postgres_reservations_long_ids_and_inbox(alembic_cfg, monkeypatch, tmp_path):
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.core.config import settings
    from src.services.chat_adapter import ChannelEvent
    from src.services.mapping import MappingStorage
    from src.services.poll_cursor import PollCursorStore
    from src.services.provisioner import InstanceProvisioner, ProvisioningError

    command.upgrade(alembic_cfg, "head")
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "localhost")
    monkeypatch.setattr(settings, "provisioning_max_instances", 1)
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))

    async def run():
        engine = create_async_engine(URL)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr("src.services.mapping.async_session_factory", factory)
        monkeypatch.setattr("src.services.poll_cursor.async_session_factory", factory)
        try:
            a, b = InstanceProvisioner(MappingStorage()), InstanceProvisioner(MappingStorage())
            user = "x" * 128
            results = await asyncio.gather(a.provision_instance("teams", user), b.provision_instance("teams", user))
            assert results[0] == results[1]
            assert results[0].instance_uuid
            assert len(list(tmp_path.glob("*/workspace/AGENTS.md"))) == 1
            with pytest.raises(ProvisioningError, match="capacity"):
                await b.provision_instance("telegram", "another")
            assert await MappingStorage().count_instances() == 1

            inbox = PollCursorStore("telegram")
            event = ChannelEvent("u", "room", "question", "msg", provider="telegram")
            await asyncio.gather(*(inbox.accept(5, [(5, event)]) for _ in range(2)))
            delivered = []

            async def handle(message):
                delivered.append(message.text)
                await asyncio.sleep(0.02)

            await asyncio.gather(inbox.deliver_pending(handle), inbox.deliver_pending(handle))
            assert delivered == ["question"]

            # Reuse the claim with the same event ID in two different providers.
            other = PollCursorStore("vk_teams")
            for store in (inbox, other):
                message = ChannelEvent("u", "room", store.provider, "next", provider=store.provider)
                await store.accept(6, [(6, message)])
            for store in (inbox, other):
                delivered.clear()
                await store.deliver_pending(handle)
                await store.deliver_pending(handle)
                assert delivered == [store.provider]
        finally:
            await engine.dispose()

    asyncio.run(run())
