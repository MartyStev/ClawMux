"""Downloaded attachments: configurable file mode instead of a hard-coded world-writable 0666."""

import asyncio
import os
import stat

import httpx
import pytest
from pydantic import ValidationError

import src.services.file_manager as fm_mod
from src.core.config import Settings, settings
from src.core.security import security_problems
from src.services.file_manager import save_streamed_file

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX modes")

UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(fm_mod.settings, "workspace_base_path", str(tmp_path))
    return tmp_path


def _download(workspace) -> str:
    async def run():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"data"))
        async with httpx.AsyncClient(transport=transport) as c:
            result = await save_streamed_file(c, "https://x/f", "a.txt", UUID)
        return result.host_path

    return asyncio.run(run())


def test_default_mode_is_unchanged(workspace):
    assert stat.S_IMODE(os.stat(_download(workspace)).st_mode) == 0o666


def test_configured_mode_is_applied_regardless_of_umask(workspace, monkeypatch):
    monkeypatch.setattr(settings, "attachment_file_mode", "640")
    old = os.umask(0o077)
    try:
        assert stat.S_IMODE(os.stat(_download(workspace)).st_mode) == 0o640
    finally:
        os.umask(old)


@pytest.mark.parametrize("value", ["999", "abc", "", "1777", "-1"])
def test_invalid_mode_is_rejected_at_startup(value):
    with pytest.raises(ValidationError):
        Settings(attachment_file_mode=value)


@pytest.mark.parametrize("value,expected", [("664", 0o664), ("0640", 0o640), ("0o600", 0o600), ("666", 0o666)])
def test_mode_accepts_common_octal_spellings(value, expected):
    assert Settings(attachment_file_mode=value).attachment_file_mode_bits == expected


def test_world_writable_mode_is_a_security_problem(monkeypatch):
    monkeypatch.setattr(settings, "attachment_file_mode", "666")
    assert any("ATTACHMENT_FILE_MODE" in p for p in security_problems())
    monkeypatch.setattr(settings, "attachment_file_mode", "664")
    assert not any("ATTACHMENT_FILE_MODE" in p for p in security_problems())
