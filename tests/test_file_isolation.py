"""Tenant isolation for inbound downloads and outbound file paths."""

import asyncio
import os

import httpx
import pytest

import src.services.file_manager as fm_mod
from src.services.file_manager import FileManager, save_streamed_file

UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "66666666-7777-8888-9999-aaaaaaaaaaaa"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")


@pytest.fixture()
def base(tmp_path, monkeypatch):
    root = tmp_path / "configs"
    (root / UUID_A / "workspace").mkdir(parents=True)
    (root / UUID_B / "workspace" / "downloads").mkdir(parents=True)
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(root))
    return root


def _client(body: bytes = b"payload") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))


# ── Inbound: downloads dir symlink ─────────────────────────────────────────────


def test_downloads_symlink_to_other_tenant_is_rejected(base):
    async def scenario():
        victim = base / UUID_B / "workspace" / "downloads"
        os.symlink(victim, base / UUID_A / "workspace" / "downloads")

        async with _client() as c:
            result = await save_streamed_file(c, "https://x/f", "evil.txt", UUID_A)

        assert result is None
        assert list(victim.iterdir()) == []

    asyncio.run(scenario())


def test_downloads_symlink_to_own_config_dir_is_rejected(base):
    async def scenario():
        os.symlink(base / UUID_A, base / UUID_A / "workspace" / "downloads")

        async with _client() as c:
            result = await save_streamed_file(c, "https://x/f", "openclaw.json", UUID_A)

        assert result is None
        assert not (base / UUID_A / "openclaw.json").exists()

    asyncio.run(scenario())


def test_dangling_file_symlink_is_not_followed(base):
    async def scenario():
        downloads = base / UUID_A / "workspace" / "downloads"
        downloads.mkdir()
        target = base / UUID_B / "workspace" / "planted.txt"
        os.symlink(target, downloads / "report.txt")

        async with _client(b"data") as c:
            result = await save_streamed_file(c, "https://x/f", "report.txt", UUID_A)

        assert result is not None
        assert not target.exists()
        assert result.filename != "report.txt"
        assert os.path.islink(downloads / "report.txt")
        assert open(result.host_path, "rb").read() == b"data"

    asyncio.run(scenario())


def test_normal_download_still_works(base):
    async def scenario():
        async with _client(b"hello") as c:
            result = await save_streamed_file(c, "https://x/f", "ok.txt", UUID_A)

        assert result is not None
        assert result.host_path == f"{base}/{UUID_A}/workspace/downloads/ok.txt"
        assert open(result.host_path, "rb").read() == b"hello"
        assert (os.stat(result.host_path).st_mode & 0o777) == 0o666

    asyncio.run(scenario())


def test_collision_gets_suffix_without_overwriting(base):
    async def scenario():
        downloads = base / UUID_A / "workspace" / "downloads"
        downloads.mkdir()
        (downloads / "a.txt").write_text("old")

        async with _client(b"new") as c:
            result = await save_streamed_file(c, "https://x/f", "a.txt", UUID_A)

        assert result is not None and result.filename != "a.txt"
        assert (downloads / "a.txt").read_text() == "old"

    asyncio.run(scenario())


def test_mattermost_download_rejects_symlinked_downloads(base):
    async def scenario():
        victim = base / UUID_B / "workspace" / "downloads"
        os.symlink(victim, base / UUID_A / "workspace" / "downloads")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/info"):
                return httpx.Response(200, json={"name": "x.txt", "size": 3})
            return httpx.Response(200, content=b"abc")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://mm/api/v4") as c:
            files = await FileManager(c).download_attachments(["fid1"], UUID_A)

        assert files == []
        assert list(victim.iterdir()) == []

    asyncio.run(scenario())


def test_mattermost_download_writes_inside_tenant(base):
    async def scenario():
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/info"):
                return httpx.Response(200, json={"name": "x.txt", "size": 3})
            return httpx.Response(200, content=b"abc")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://mm/api/v4") as c:
            files = await FileManager(c).download_attachments(["fid1"], UUID_A)

        assert len(files) == 1
        assert open(files[0].host_path, "rb").read() == b"abc"

    asyncio.run(scenario())
