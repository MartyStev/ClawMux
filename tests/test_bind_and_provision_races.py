"""bind_user_instance must be idempotent and conflict-safe; provisioning must be once per identity."""

import asyncio
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from src.core.config import settings
from src.core.models import AppUser, Instance, UserIdentity, UserInstance
from src.services.mapping import DeviceCredentials, MappingConflictError, MappingStorage
from src.services.provisioner import InstanceProvisioner

pytest.importorskip("aiosqlite")


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))


UUID_1 = "11111111-1111-1111-1111-111111111111"
UUID_2 = "22222222-2222-2222-2222-222222222222"


def _creds(tag: str) -> DeviceCredentials:
    return DeviceCredentials(f"dev-{tag}", f"pub-{tag}", f"priv-{tag}", f"dt-{tag}", f"gt-{tag}")


def _bind(storage, user="u1", uuid=UUID_1, tag="a", provider="telegram", external=None):
    return storage.bind_user_instance(
        provider=provider,
        provider_user_id=user,
        instance_uuid=uuid,
        instance_url=f"ws://openclaw-gw-{uuid}:18789/ws",
        credentials=_creds(tag),
        external_user_id=external,
    )


async def _count(factory, model) -> int:
    async with factory() as s:
        return int(await s.scalar(select(func.count()).select_from(model)))


def test_bind_is_idempotent(sqlite_db):
    storage = MappingStorage()

    async def run():
        await _bind(storage)
        await _bind(storage)
        return [await _count(sqlite_db, m) for m in (AppUser, UserIdentity, Instance, UserInstance)]

    assert asyncio.run(run()) == [1, 1, 1, 1]


def test_rebinding_user_to_new_instance_replaces_assignment(sqlite_db):
    storage = MappingStorage()

    async def run():
        await _bind(storage, uuid=UUID_1, tag="a")
        await _bind(storage, uuid=UUID_2, tag="b")
        async with sqlite_db() as s:
            rows = (await s.execute(select(UserInstance.user_id, UserInstance.instance_uuid))).all()
        info = await storage.get_instance_by_identity("telegram", "u1")
        return rows, info

    rows, info = asyncio.run(run())
    assert rows == [("telegram:u1", UUID_2)]
    assert info.credentials.gateway_token == "gt-b"


def test_instance_bound_to_other_user_is_not_taken_over(sqlite_db):
    storage = MappingStorage()

    async def run():
        await _bind(storage, user="victim", uuid=UUID_1, tag="victim")
        with pytest.raises(MappingConflictError):
            await _bind(storage, user="attacker", uuid=UUID_1, tag="attacker")
        async with sqlite_db() as s:
            return await s.scalar(select(Instance.gateway_token).where(Instance.instance_uuid == UUID_1))

    assert asyncio.run(run()) == "gt-victim"


def test_identity_owned_by_other_app_user_conflicts(sqlite_db):
    storage = MappingStorage()

    async def run():
        async with sqlite_db() as s, s.begin():
            s.add(AppUser(id="legacy-user", external_user_id="legacy", role="user"))
            s.add(UserIdentity(user_id="legacy-user", provider="telegram", provider_user_id="u1"))
        with pytest.raises(MappingConflictError):
            await _bind(storage, user="u1")

    asyncio.run(run())


def test_external_user_id_collision_conflicts(sqlite_db):
    storage = MappingStorage()

    async def run():
        await _bind(storage, user="u1", uuid=UUID_1, external="ext-1")
        with pytest.raises(MappingConflictError):
            await _bind(storage, user="u2", uuid=UUID_2, external="ext-1")

    asyncio.run(run())


def test_concurrent_first_messages_provision_a_single_instance(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    storage = MappingStorage()
    provisioner = InstanceProvisioner(storage)

    async def run():
        with patch.object(provisioner, "_provision_mock", wraps=provisioner._provision_mock) as spy:
            results = await asyncio.gather(*(provisioner.provision_instance("telegram", "u1") for _ in range(5)))
            return spy.call_count, results, await _count(sqlite_db, Instance)

    calls, results, instances = asyncio.run(run())
    assert calls == 1
    assert instances == 1
    assert len({r.credentials.device_id for r in results}) == 1


def test_provisioning_lock_table_does_not_leak(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    provisioner = InstanceProvisioner(MappingStorage())

    async def run():
        await asyncio.gather(*(provisioner.provision_instance("telegram", f"u{i}") for i in range(5)))

    asyncio.run(run())
    assert provisioner._identity_locks == {}
