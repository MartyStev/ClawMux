"""Shared fixtures: real SQLite database wired into MappingStorage."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.functions import now


@compiles(now, "sqlite")
def _compile_now_sqlite(element, compiler, **kw):  # noqa: ANN001, ARG001
    return "CURRENT_TIMESTAMP"


@pytest.fixture()
def sqlite_db(monkeypatch, tmp_path):
    import src.services.mapping as mapping_module
    from src.core.models import Base

    engine = create_async_engine(
        # Concurrent sessions must not share one transaction. With an in-memory
        # StaticPool, closing a reader can roll back another session's writes.
        f"sqlite+aiosqlite:///{tmp_path}/test.db",
        poolclass=NullPool,
        connect_args={"timeout": 10},
    )

    async def _create() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create())
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(mapping_module, "async_session_factory", factory)
    import src.services.poll_cursor as poll_cursor_module

    monkeypatch.setattr(poll_cursor_module, "async_session_factory", factory)
    yield factory
    asyncio.run(engine.dispose())
