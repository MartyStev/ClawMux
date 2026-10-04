"""Migrations against a real Postgres: upgrade, no model/DB drift, downgrade, re-upgrade.

Skipped unless TEST_POSTGRES_URL points at a throwaway database, e.g.
  docker run --rm -d -e POSTGRES_USER=router -e POSTGRES_PASSWORD=router -e POSTGRES_DB=ws_router -p 55432:5432 postgres:16-alpine
  TEST_POSTGRES_URL=postgresql+asyncpg://router:router@localhost:55432/ws_router pytest tests/test_migrations_postgres.py
"""

import os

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
