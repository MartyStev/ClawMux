"""Administrative tools run against disposable resources only."""

import asyncio
import os
import subprocess
import sys

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.models import Base


@pytest.mark.parametrize(
    "provider,instance,expected",
    [
        ("other", "11111111-2222-3333-4444-555555555555", "--provider must be"),
        ("mattermost", "bad", "--instance-uuid must be"),
    ],
)
def test_onboarding_rejects_bad_inputs_before_docker(provider, instance, expected, tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 99\n")
    docker.chmod(0o755)
    result = subprocess.run(
        [
            "sh",
            "scripts/onboard_user.sh",
            "--app-user-id",
            "u",
            "--external-user-id",
            "e",
            "--provider-user-id",
            "test",
            "--instance-uuid",
            instance,
            "--provider",
            provider,
        ],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1 and expected in result.stderr


def test_rotation_dry_run_and_repeated_rotation(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/rotation.db"
    old, new = Fernet.generate_key(), Fernet.generate_key()

    async def raw_values(create=False):
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                if create:
                    await conn.run_sync(Base.metadata.create_all)
                    await conn.execute(
                        text(
                            "INSERT INTO instance (instance_uuid,instance_url,device_id,public_key_b64,private_key_b64,device_token,gateway_token) "
                            "VALUES ('test','ws://mock','dev','pub','one','two','three')"
                        )
                    )
                    await conn.execute(
                        text("INSERT INTO poll_inbox (provider,event_id,payload) VALUES ('telegram',1,'pending')")
                    )
                return (
                    await conn.execute(
                        text(
                            "SELECT private_key_b64,device_token,gateway_token,payload FROM instance CROSS JOIN poll_inbox"
                        )
                    )
                ).one()
        finally:
            await engine.dispose()

    def run(keys, *options):
        return subprocess.run(
            [sys.executable, "scripts/encrypt_existing_credentials.py", *options],
            env={**os.environ, "DATABASE_URL": url, "CREDENTIAL_ENCRYPTION_KEYS": keys},
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    plain = asyncio.run(raw_values(True))
    run(old.decode())
    before = asyncio.run(raw_values())
    keys = f"{new.decode()},{old.decode()}"
    run(keys, "--rotate", "--dry-run")
    assert asyncio.run(raw_values()) == before
    run(keys, "--rotate")
    rotated = asyncio.run(raw_values())
    assert [Fernet(new).decrypt(v.removeprefix("fernet:v1:")).decode() for v in rotated] == list(plain)
    assert "updated: 0" in run(new.decode(), "--rotate")
    assert asyncio.run(raw_values()) == rotated
