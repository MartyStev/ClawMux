"""
ClawMux — Persistent polling cursors.

Long-poll adapters (Telegram getUpdates offset, VK Teams lastEventId) must
survive restarts: providers buffer updates (Telegram ~24h), and after a cold
start with cursor=0 the whole backlog is replayed into the router — old
messages re-processed with fresh idempotency keys.

Cursors are stored in the `poll_cursor` table. Monotonic writes only (a
smaller value never overwrites a larger one). A failed save degrades to
in-memory behaviour with a warning — polling must not stop because of it. A
failed load does NOT fall back to 0 (that replays the whole backlog): it is
retried and then raised, so the adapter start fails and gets re-run by the
listener supervisor.
"""

import asyncio

import structlog
from sqlalchemy import func, select

from src.core.database import async_session_factory, dialect_insert
from src.core.models import PollCursor

logger = structlog.get_logger(__name__)

_LOAD_ATTEMPTS = 3
_LOAD_RETRY_DELAY_SEC = 1.0


class PollCursorUnavailableError(Exception):
    """Raised when the persisted cursor cannot be read from the database."""


class PollCursorStore:
    """Load/save the long-poll cursor for one provider."""

    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def load(self) -> int:
        """Last persisted cursor (0 when none stored yet). Raises PollCursorUnavailableError on DB failure."""
        last_error: Exception | None = None
        for attempt in range(1, _LOAD_ATTEMPTS + 1):
            try:
                async with async_session_factory() as session:
                    value = await session.scalar(select(PollCursor.cursor).where(PollCursor.provider == self.provider))
                return int(value or 0)
            except Exception as e:
                last_error = e
                logger.warning("poll_cursor_load_failed", provider=self.provider, attempt=attempt, error=str(e))
                if attempt < _LOAD_ATTEMPTS:
                    await asyncio.sleep(_LOAD_RETRY_DELAY_SEC * attempt)
        raise PollCursorUnavailableError(f"cannot load poll cursor for {self.provider}: {last_error}")

    async def save(self, cursor: int) -> None:
        """Persist *cursor* if it advances the stored value (single atomic upsert)."""
        try:
            async with async_session_factory() as session:
                async with session.begin():
                    stmt = dialect_insert(session, PollCursor.__table__).values(
                        provider=self.provider, cursor=int(cursor)
                    )
                    await session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["provider"],
                            set_={"cursor": stmt.excluded.cursor, "updated_at": func.now()},
                            where=PollCursor.__table__.c.cursor < stmt.excluded.cursor,
                        )
                    )
        except Exception as e:
            logger.warning("poll_cursor_save_failed", provider=self.provider, error=str(e))
