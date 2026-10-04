"""Outbound path allowlist: only workspace/output and canvas/documents may leave."""

import os

import pytest

import src.services.file_manager as fm_mod
from src.services.file_manager import container_path_to_host

UUID_A = "11111111-2222-3333-4444-555555555555"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")


@pytest.fixture()
def base(tmp_path, monkeypatch):
    root = tmp_path / "configs"
    (root / UUID_A / "workspace").mkdir(parents=True)
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(root))
    return root


# ── Outbound: only workspace/output and canvas/documents may leave ─────────────


@pytest.mark.parametrize(
    "secret",
    ["openclaw.json", "paired.json", "identity/device.json", "workspace/AGENTS.md", "workspace/downloads/in.txt"],
)
def test_outbound_outside_allowlist_rejected(base, secret):
    assert container_path_to_host(f"/home/node/.openclaw/{secret}", UUID_A) == ""


@pytest.mark.parametrize("rel", ["workspace/output/r.xlsx", "canvas/documents/site/index.html"])
def test_outbound_allowlisted_dirs_accepted(base, rel):
    host = container_path_to_host(f"/home/node/.openclaw/{rel}", UUID_A)
    assert host == f"{base}/{UUID_A}/{rel}"


def test_outbound_prefix_lookalike_dir_rejected(base):
    assert container_path_to_host("/home/node/.openclaw/workspace/output_old/x", UUID_A) == ""


def test_outbound_symlink_inside_output_to_config_rejected(base):
    out = base / UUID_A / "workspace" / "output"
    out.mkdir()
    (base / UUID_A / "openclaw.json").write_text("{}")
    os.symlink(base / UUID_A / "openclaw.json", out / "leak.json")

    assert container_path_to_host("/home/node/.openclaw/workspace/output/leak.json", UUID_A) == ""
