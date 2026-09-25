"""
ClawMux — Persistent polling cursors.

Long-poll adapters (Telegram getUpdates offset, VK Teams lastEventId) must
survive restarts: providers buffer updates (Telegram ~24h), and after a cold
start with cursor=0 the whole backlog is replayed into the router — old
messages re-processed with fresh idempotency keys.

Cursors are stored in the `poll_cursor` table. Monotonic writes only (a
smaller value never overwrites a larger one). A DB failure degrades to
in-memory behaviour with a warning — polling must not stop because of it.
"""

import structlog
from sqlalchemy import select

from src.core.database import async_session_factory
from src.core.models import PollCursor

logger = structlog.get_logger(__name__)


class PollCursorStore:
    """Load/save the long-poll cursor for one provider."""

    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def load(self) -> int:
        """Last persisted cursor; 0 when unknown or the DB is unreachable."""
        try:
            async with async_session_factory() as session:
                value = await session.scalar(select(PollCursor.cursor).where(PollCursor.provider == self.provider))
            return int(value or 0)
        except Exception as e:
            logger.warning("poll_cursor_load_failed", provider=self.provider, error=str(e))
            return 0

    async def save(self, cursor: int) -> None:
        """Persist *cursor* if it advances the stored value (monotonic)."""
        try:
            async with async_session_factory() as session:
                async with session.begin():
                    row = await session.get(PollCursor, self.provider)
                    if row is None:
                        session.add(PollCursor(provider=self.provider, cursor=int(cursor)))
                    elif row.cursor < cursor:
                        row.cursor = int(cursor)
        except Exception as e:
            logger.warning("poll_cursor_save_failed", provider=self.provider, error=str(e))
