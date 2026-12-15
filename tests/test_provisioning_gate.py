"""Who may trigger auto-provisioning, how many instances may exist, and what users are told."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import settings
from src.router import Router
from src.services.mapping import InstanceNotFoundError, MappingStorage
from src.services.mattermost import MattermostEvent
from src.services.provisioner import InstanceProvisioner, ProvisioningError, is_provisioning_allowed

pytest.importorskip("aiosqlite")


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "provisioning_allowlist", "")
    monkeypatch.setattr(settings, "provisioning_max_instances", 0)
    monkeypatch.setattr(settings, "enable_auto_provisioning", True)


@pytest.mark.parametrize(
    "allowlist,provider,user,expected",
    [
        ("", "telegram", "42", True),  # unset = open (legacy behaviour)
        ("telegram:42", "telegram", "42", True),
        ("telegram:42", "telegram", "43", False),
        ("telegram:42", "slack", "42", False),
        ("slack:*", "slack", "U1", True),
        ("slack:*", "teams", "U1", False),
        (" telegram:42 , slack:* ", "slack", "U9", True),
        ("TELEGRAM:42", "telegram", "42", True),
        ("telegram:*x", "telegram", "42", False),
    ],
)
def test_is_provisioning_allowed(monkeypatch, allowlist, provider, user, expected):
    monkeypatch.setattr(settings, "provisioning_allowlist", allowlist)
    assert is_provisioning_allowed(provider, user) is expected


def _router(provision_error: Exception | None = None):
    mapping = AsyncMock()
    mapping.get_instance_by_identity.side_effect = InstanceNotFoundError("x")
    ws_manager = MagicMock()
    ws_manager.get_cached_info.return_value = None
    adapter = AsyncMock()
    adapter.send_reply.return_value = "ph-1"
    router = Router(mapping, ws_manager, adapter)
    router._dify = None
    router.provisioner = MagicMock()
    router.provisioner.provision_instance = AsyncMock(side_effect=provision_error)
    return router, adapter


EVENT = MattermostEvent(provider="mattermost", user_id="u1", channel_id="c1", post_id="p1", text="hi", file_ids=[])


def test_user_outside_allowlist_is_not_provisioned(monkeypatch):
    monkeypatch.setattr(settings, "provisioning_allowlist", "mattermost:someone-else")
    router, adapter = _router()

    asyncio.run(router.handle_event(EVENT))

    router.provisioner.provision_instance.assert_not_called()
    assert "No OpenClaw instance" in adapter.send_reply.call_args.args[1]


def test_provisioning_failure_does_not_leak_internal_details():
    router, adapter = _router(ProvisioningError("POST http://orchestrator.internal:9000/spawn -> 500"))

    asyncio.run(router.handle_event(EVENT))

    sent = " ".join(str(c.args[1]) for c in adapter.send_reply.call_args_list)
    assert "orchestrator.internal" not in sent and "9000" not in sent
    assert "Failed to initialize" in sent


def test_instance_cap_blocks_new_provisioning(sqlite_db, monkeypatch):
    from src.core.models import Instance

    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    monkeypatch.setattr(settings, "provisioning_max_instances", 2)
    provisioner = InstanceProvisioner(MappingStorage())

    async def run():
        for i in range(2):
            await provisioner.provision_instance("telegram", f"user{i}")
        with pytest.raises(ProvisioningError, match="capacity"):
            await provisioner.provision_instance("telegram", "user-over-cap")
        # an already provisioned user is still served, the cap only blocks new instances
        again = await provisioner.provision_instance("telegram", "user0")
        async with sqlite_db() as s:
            from sqlalchemy import func, select

            return again, await s.scalar(select(func.count()).select_from(Instance))

    again, total = asyncio.run(run())
    assert again is not None and total == 2


def test_zero_cap_means_unlimited(sqlite_db, monkeypatch):
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    provisioner = InstanceProvisioner(MappingStorage())

    async def run():
        for i in range(3):
            await provisioner.provision_instance("telegram", f"user{i}")

    asyncio.run(run())


@pytest.mark.anyio
async def test_two_replicas_compete_for_last_slot(sqlite_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    monkeypatch.setattr(settings, "provisioning_max_instances", 1)
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))
    outcomes = await asyncio.gather(
        *(InstanceProvisioner(MappingStorage()).provision_instance("telegram", uid) for uid in ("a", "b")),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, ProvisioningError) for outcome in outcomes) == 1
    assert await MappingStorage().count_instances() == 1


@pytest.mark.anyio
async def test_long_provider_id_works_and_overflow_is_rejected_before_provisioning(sqlite_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "")
    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))
    storage = MappingStorage()
    provisioner = InstanceProvisioner(storage)
    info = await provisioner.provision_instance("teams", "a" * 128)
    assert await storage.get_instance_by_identity("teams", "a" * 128) == info
    with pytest.raises(ProvisioningError):
        await provisioner.provision_instance("teams", "a" * 129)
    assert await storage.count_instances() == 1
