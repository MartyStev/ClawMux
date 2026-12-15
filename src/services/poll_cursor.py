"""
ClawMux — Persistent polling cursors.

Long-poll adapters (Telegram getUpdates offset, VK Teams lastEventId) must
survive restarts: providers buffer updates (Telegram ~24h), and after a cold
start with cursor=0 the whole backlog is replayed into the router — old
messages re-processed with fresh idempotency keys.

Cursors are stored in the `poll_cursor` table. Monotonic writes only (a
smaller value never overwrites a larger one). Adapters use accept() to persist
normalized events in the same transaction. An unsuccessful commit leaves
the local cursor unchanged. A failed initial load is retried by the supervisor.
"""

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict

import structlog
from sqlalchemy import delete, func, select, update

from src.core.database import async_session_factory, dialect_insert
from src.core.models import PollCursor, PollInbox
from src.services.chat_adapter import ChannelEvent
from src.utils.tasks import fire_and_forget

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

    async def accept(self, cursor: int, events: list[tuple[int, ChannelEvent]]) -> None:
        """Commit pending work before acknowledging the provider. Failures must stop cursor advancement."""
        async with async_session_factory() as session, session.begin():
            await session.execute(
                dialect_insert(session, PollCursor.__table__)
                .values(provider=self.provider, cursor=0)
                .on_conflict_do_nothing()
            )
            state = (
                await session.scalars(select(PollCursor).where(PollCursor.provider == self.provider).with_for_update())
            ).one()
            for event_id, event in events:
                if state.cursor < event_id <= cursor:
                    payload = asdict(event)
                    payload["delivery_key"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"clawmux:{self.provider}:{event_id}"))
                    await session.execute(
                        dialect_insert(session, PollInbox.__table__)
                        .values(
                            provider=self.provider,
                            event_id=event_id,
                            payload=json.dumps(payload),
                        )
                        .on_conflict_do_nothing()
                    )
            state.cursor = max(state.cursor, cursor)

    async def deliver_pending(self, handler: Callable[[ChannelEvent], Awaitable[None]]) -> None:
        """Claim a bounded batch, releasing the DB connection before network I/O."""
        owner = str(uuid.uuid4())
        now = int(time.time())
        available = (PollInbox.provider == self.provider, PollInbox.lease_until <= now)
        async with async_session_factory() as session, session.begin():
            ids = (
                select(PollInbox.event_id)
                .where(*available)
                .order_by(PollInbox.event_id)
                .limit(32)
                .with_for_update(skip_locked=True)
            )
            rows = (
                await session.execute(
                    # The claim session has no loaded entities. Skip ORM synchronization
                    # so RETURNING cannot prepend the composite key (provider, event_id).
                    update(PollInbox)
                    .execution_options(synchronize_session=False)
                    .where(*available, PollInbox.event_id.in_(ids))
                    .values(lease_until=now + 90, owner=owner)
                    .returning(PollInbox.event_id, PollInbox.payload)
                )
            ).all()
        if not rows:
            return

        owned = (PollInbox.provider == self.provider, PollInbox.owner == owner)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    async with async_session_factory() as session, session.begin():
                        await session.execute(update(PollInbox).where(*owned).values(lease_until=int(time.time()) + 90))
                except Exception:
                    logger.exception("poll_lease_renewal_failed", provider=self.provider)

        async def deliver(event_id: int, payload: str) -> None:
            try:
                await handler(ChannelEvent(**json.loads(payload)))
                async with async_session_factory() as session, session.begin():
                    await session.execute(delete(PollInbox).where(*owned, PollInbox.event_id == event_id))
            except Exception:
                logger.exception("poll_delivery_failed", provider=self.provider, event_id=event_id)

        renewal = asyncio.create_task(heartbeat())
        try:
            await asyncio.gather(*(deliver(i, payload) for i, payload in sorted(rows)))
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            async with async_session_factory() as session, session.begin():
                await session.execute(
                    update(PollInbox).where(*owned).values(owner="", lease_until=int(time.time()) + 5)
                )

    async def worker(self, handler: Callable[[ChannelEvent], Awaitable[None]]) -> None:
        """Cancelling intake leaves the current batch in the application's shutdown drain."""
        while True:
            try:
                await asyncio.shield(fire_and_forget(self.deliver_pending(handler), name=f"{self.provider}-batch"))
            except Exception:
                logger.exception("poll_inbox_unavailable", provider=self.provider)
            await asyncio.sleep(0.5)
