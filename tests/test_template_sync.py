from unittest.mock import MagicMock, patch

import pytest

from src.core.config import settings
from src.services.provisioner import InstanceProvisioner


@pytest.mark.anyio
async def test_seed_workspace_template(tmp_path):
    # Setup temp template and configs dir
    template_dir = tmp_path / "templates" / "default_workspace"
    template_dir.mkdir(parents=True)
    (template_dir / "AGENTS.md").write_text("# Hello {{USER_ID}} in {{PROVIDER}}", encoding="utf-8")
    sub_dir = template_dir / "subagents"
    sub_dir.mkdir()
    (sub_dir / "sec.md").write_text("Security subagent for {{UUID}}", encoding="utf-8")

    base_configs_dir = tmp_path / "configs"

    mapping = MagicMock()
    provisioner = InstanceProvisioner(mapping)

    with (
        patch.object(settings, "workspace_template_path", str(template_dir)),
        patch.object(settings, "workspace_base_path", str(base_configs_dir)),
    ):
        await provisioner._seed_workspace_template("inst-uuid-777", "telegram", "user-999")

        dest_workspace = base_configs_dir / "inst-uuid-777" / "workspace"
        assert dest_workspace.exists()

        agents_content = (dest_workspace / "AGENTS.md").read_text(encoding="utf-8")
        assert agents_content == "# Hello user-999 in telegram"

        sec_content = (dest_workspace / "subagents" / "sec.md").read_text(encoding="utf-8")
        assert sec_content == "Security subagent for inst-uuid-777"


@pytest.mark.anyio
async def test_failed_workspace_initialization_releases_capacity(sqlite_db, tmp_path, monkeypatch):
    from src.services.mapping import MappingStorage
    from src.services.provisioner import ProvisioningError

    monkeypatch.setattr(settings, "workspace_base_path", str(tmp_path))
    monkeypatch.setattr(settings, "workspace_template_path", str(tmp_path / "missing"))
    monkeypatch.setattr(settings, "provisioning_driver", "mock")
    monkeypatch.setattr(settings, "provisioning_allowed_instance_hosts", "localhost")
    monkeypatch.setattr(settings, "provisioning_max_instances", 1)
    storage = MappingStorage()
    provisioner = InstanceProvisioner(storage)
    with pytest.raises(ProvisioningError, match="template"):
        await provisioner.provision_instance("telegram", "user1")
    assert await storage.count_instances() == 0
    monkeypatch.setattr(settings, "workspace_template_path", "templates/default_workspace")
    created = await provisioner.provision_instance("telegram", "user2")
    assert (tmp_path / created.instance_uuid / "workspace" / "AGENTS.md").exists()
