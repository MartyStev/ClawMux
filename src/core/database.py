"""
ClawMux — Database engine & session factory.

Uses SQLAlchemy 2.0 async with asyncpg driver.
"""

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.core.config import settings


def engine_options(url: str) -> dict[str, Any]:
    """create_async_engine() keyword arguments derived from the DB_* settings."""
    options: dict[str, Any] = {"echo": False}
    if url.startswith("sqlite"):
        return options  # test databases: no pool sizing, no asyncpg arguments

    options.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_sec,
        pool_recycle=settings.db_pool_recycle_sec,
        pool_pre_ping=settings.db_pool_pre_ping,
    )
    if url.startswith("postgresql+asyncpg"):
        server_settings = {"application_name": "clawmux"}
        if settings.db_statement_timeout_ms > 0:
            server_settings["statement_timeout"] = str(settings.db_statement_timeout_ms)
        if settings.db_idle_in_transaction_timeout_ms > 0:
            server_settings["idle_in_transaction_session_timeout"] = str(settings.db_idle_in_transaction_timeout_ms)
        connect_args: dict[str, Any] = {
            "timeout": settings.db_connect_timeout_sec,
            "server_settings": server_settings,
        }
        if settings.db_command_timeout_sec > 0:
            connect_args["command_timeout"] = settings.db_command_timeout_sec
        if settings.db_pgbouncer:
            # PgBouncer in transaction mode cannot serve prepared statements
            connect_args["statement_cache_size"] = 0
            connect_args["prepared_statement_cache_size"] = 0
        options["connect_args"] = connect_args
    return options


engine: AsyncEngine = create_async_engine(settings.database_url, **engine_options(settings.database_url))

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def dialect_insert(session: AsyncSession, table: Any) -> Any:
    """Dialect-specific INSERT supporting ON CONFLICT (Postgres in production, SQLite in tests)."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert(table)
    if dialect == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"Unsupported dialect for upsert: {dialect}")


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Dependency — yield an async session."""
    async with async_session_factory() as session:
        yield session


async def dispose_engine() -> None:
    """Close all connections (for graceful shutdown)."""
    await engine.dispose()
