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
