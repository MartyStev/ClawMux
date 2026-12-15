"""
ClawMux — WebSocket Connection Manager.

Manages persistent WS connections to OpenClaw instances.

Key changes vs v1:
  - Connections are PERSISTENT — never closed on idle (proactive messages need live WS)
  - Per-user guardian task monitors listen_loop health and auto-reconnects
  - Accepts on_proactive(user_id, text) callback for proactive message delivery
  - Stores InstanceInfo per user for reconnection without user interaction
"""

import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog

from src.core.config import settings
from src.services.instance_target import InstanceTargetError, validate_instance_url
from src.services.mapping import DEFAULT_PROVIDER, InstanceInfo, InstanceNotFoundError, MappingStorage
from src.services.openclaw_client import OpenClawClient, OpenClawConnectionError
from src.utils.metrics import ws_active_connections, ws_errors_total

logger = structlog.get_logger(__name__)

_GUARDIAN_POLL_SEC = 60.0
_GUARDIAN_PAUSE_SEC = 5.0
_GUARDIAN_BACKOFF_BASE_SEC = 10.0
_GUARDIAN_BACKOFF_MAX_SEC = 300.0


class WSConnectionManager:
    """
    Connection pool for OpenClaw WebSocket clients.

    - 1 user = 1 persistent WS connection with background listen loop
    - Per-user guardian task auto-reconnects on disconnect
    - Proactive messages from OpenClaw are forwarded via on_proactive callback
    """

    def __init__(
        self,
        on_proactive: Callable[..., Awaitable[None]] | None = None,
        mapping: MappingStorage | None = None,
    ):
        """
        Args:
            on_proactive: Called when OpenClaw sends a proactive message.
                          Signature: async def on_proactive(user_id: str, text: str)
        """
        self._on_proactive = on_proactive
        self._mapping = mapping
        self._clients: dict[str, OpenClawClient] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # Serializes whole logical sends (send + reconnect-retry) per user,
        # so concurrent sends can't race into double reconnects or interleave.
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._user_info: dict[str, InstanceInfo] = {}  # stored for reconnect
        self._guardian_tasks: dict[str, asyncio.Task] = {}
        self._last_active: dict[str, float] = {}  # user_id → last message timestamp
        self._shutting_down = False
        self._cleanup_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Start the periodic idle-connection cleanup loop. Call once from the app lifespan."""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._shutting_down = False
            self._cleanup_task = asyncio.create_task(
                self._cleanup_loop(),
                name="ws-idle-cleanup",
            )

    def _get_lock(self, user_id: str) -> asyncio.Lock:
        if user_id not in self._locks:
            self._locks[user_id] = asyncio.Lock()
        return self._locks[user_id]

    def _get_send_lock(self, user_id: str) -> asyncio.Lock:
        if user_id not in self._send_locks:
            self._send_locks[user_id] = asyncio.Lock()
        return self._send_locks[user_id]

    def get_cached_info(self, user_id: str) -> InstanceInfo | None:
        """Return cached InstanceInfo if we already have a connection for this user."""
        return self._user_info.get(user_id)

    def set_proactive_handler(self, handler: Callable[..., Awaitable[None]]) -> None:
        self._on_proactive = handler

    def _make_proactive_cb(self, user_id: str, source: InstanceInfo | None = None) -> Callable[[str], Awaitable[None]]:
        """Create a proactive callback bound to a specific user_id."""

        async def _cb(text: str, channel_id: str = "") -> None:
            if self._on_proactive is None or self._shutting_down:
                return
            if source is not None and (
                self._user_info.get(user_id) != source or not await self._current(user_id, source)
            ):
                return
            provider, sep, uid = user_id.partition(":")
            if not sep:
                await self._on_proactive(user_id, text)
            else:
                await self._on_proactive(uid, text, provider=provider, channel_id=channel_id)

        return _cb

    async def _current(self, user_id: str, info: InstanceInfo) -> bool:
        if self._mapping is None:
            return True
        provider, sep, uid = user_id.partition(":")
        try:
            current = await self._mapping.get_instance_by_identity(
                provider if sep else DEFAULT_PROVIDER, uid if sep else user_id, fresh=True
            )
        except InstanceNotFoundError:
            return False
        return current == info

    async def get_or_create(self, user_id: str, info: InstanceInfo) -> OpenClawClient:
        """
        Return an existing connected client or create a new one.
        Thread-safe via per-user asyncio.Lock.
        """
        lock = self._get_lock(user_id)
        async with lock:
            client = self._clients.get(user_id)

            if client is not None and client.is_connected and self._user_info.get(user_id) == info:
                logger.debug("connection_reused", user_id=user_id)
                return client

            new_client = await self._replace_client_locked(user_id, info)
            self._start_guardian(user_id)
            return new_client

    async def _replace_client_locked(self, user_id: str, info: InstanceInfo) -> OpenClawClient:
        """Close any current client and install a freshly connected one. Caller holds the user lock."""
        try:
            validate_instance_url(info.instance_url)
        except InstanceTargetError as e:
            logger.error("instance_url_rejected", user_id=user_id, error=str(e))
            raise OpenClawConnectionError(str(e)) from e

        old_client = self._clients.get(user_id)
        if old_client is not None:
            logger.info("closing_stale_connection", user_id=user_id)
            await old_client.close()

        new_client = OpenClawClient(
            instance_url=info.instance_url,
            credentials=info.credentials,
            on_proactive=self._make_proactive_cb(user_id, info),
        )
        try:
            await self._connect_with_retry(user_id, new_client)
        except BaseException:
            await new_client.close()
            raise

        self._clients[user_id] = new_client
        self._user_info[user_id] = info
        ws_active_connections.set(len(self._clients))
        return new_client

    async def _sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)

    async def _connect_with_retry(self, user_id: str, client: OpenClawClient) -> None:
        max_retries = settings.ws_reconnect_max_retries
        base_delay = settings.ws_reconnect_base_delay_sec
        last_error = None

        for attempt in range(1, max_retries + 1):
            try:
                await client.connect()
                logger.info("connection_established", user_id=user_id, attempt=attempt)
                return
            except OpenClawConnectionError as e:
                last_error = e
                if attempt < max_retries:
                    delay = base_delay * (2 ** (attempt - 1))
                    logger.warning(
                        "connection_retry",
                        user_id=user_id,
                        attempt=attempt,
                        max_retries=max_retries,
                        delay_sec=delay,
                        error=str(e),
                    )
                    await asyncio.sleep(delay)

        logger.error("connection_failed_all_retries", user_id=user_id, error=str(last_error))
        ws_errors_total.labels(error_type="connect_failed").inc()
        raise OpenClawConnectionError(f"Failed to connect after {max_retries} attempts: {last_error}")

    def _start_guardian(self, user_id: str) -> None:
        """Start the guardian task for a user unless one is already running."""
        existing = self._guardian_tasks.get(user_id)
        if existing is not None and not existing.done():
            return
        self._guardian_tasks[user_id] = asyncio.create_task(
            self._guardian_loop(user_id),
            name=f"guardian-{user_id[:8]}",
        )

    async def _guardian_loop(self, user_id: str) -> None:
        """
        Monitor connection health and reconnect on disconnect, with capped
        exponential backoff while reconnects keep failing.
        """
        logger.info("guardian_started", user_id=user_id)
        failures = 0
        try:
            while not self._shutting_down:
                client = self._clients.get(user_id)
                if client is None:
                    break
                if not await client.wait_closed(_GUARDIAN_POLL_SEC):
                    continue
                if self._shutting_down:
                    break

                error = client.listen_error
                logger.info("guardian_detected_disconnect", user_id=user_id, error=str(error) if error else None)
                await self._sleep(_GUARDIAN_PAUSE_SEC)

                info = self._user_info.get(user_id)
                if info is None:
                    logger.warning("guardian_no_info", user_id=user_id)
                    break

                try:
                    async with self._get_lock(user_id):
                        # close_connection may have run while we waited for the lock
                        if self._clients.get(user_id) is not client or self._user_info.get(user_id) != info:
                            continue
                        if not await self._current(user_id, info):
                            self._clients.pop(user_id, None)
                            self._user_info.pop(user_id, None)
                            ws_active_connections.set(len(self._clients))
                            await client.close()
                            break
                        await self._replace_client_locked(user_id, info)
                except Exception as e:
                    failures += 1
                    delay = min(_GUARDIAN_BACKOFF_MAX_SEC, _GUARDIAN_BACKOFF_BASE_SEC * 2 ** (failures - 1))
                    delay += random.uniform(0, delay * 0.1)  # noqa: S311 — jitter, not security
                    logger.error(
                        "guardian_reconnect_failed",
                        user_id=user_id,
                        attempt=failures,
                        retry_in_sec=round(delay, 1),
                        error=str(e),
                    )
                    await self._sleep(delay)
                    continue

                failures = 0
                logger.info("guardian_reconnected", user_id=user_id)
        finally:
            logger.info("guardian_stopped", user_id=user_id)

    async def send_message(
        self,
        user_id: str,
        info: InstanceInfo,
        message: str,
        session_key: str = "agent:main:main",
        on_stream: Callable[[str], Awaitable[None]] | None = None,
        idempotency_key: str | None = None,
        reply_channel: str = "",
    ) -> tuple[str, list[str]]:
        """
        Send a message to user's OpenClaw instance and get the response.
        Returns a tuple of (response_text, media_paths).
        Handles reconnection if the WS drops mid-flight.

        One logical send = one idempotencyKey reused across the retry, so a
        disconnect after OpenClaw already accepted the message cannot cause
        duplicate processing.
        """
        self._last_active[user_id] = time.time()  # track activity for idle cleanup
        idempotency_key = idempotency_key or str(uuid.uuid4())

        try:
            async with self._get_send_lock(user_id):
                if not await self._current(user_id, info):
                    raise InstanceNotFoundError(user_id)
                client = await self.get_or_create(user_id, info)

                try:
                    return await client.send_message(
                        message,
                        session_key=session_key,
                        on_stream=on_stream,
                        idempotency_key=idempotency_key,
                        reply_channel=reply_channel,
                    )
                except Exception as e:
                    logger.warning("send_failed_reconnecting", user_id=user_id, error=str(e))
                    await client.close()
                    if not await self._current(user_id, info):
                        raise InstanceNotFoundError(user_id) from e
                    client = await self.get_or_create(user_id, info)
                    return await client.send_message(
                        message,
                        session_key=session_key,
                        on_stream=on_stream,
                        idempotency_key=idempotency_key,
                        reply_channel=reply_channel,
                    )
        finally:
            # A long streamed answer must not look idle to the cleanup loop.
            self._last_active[user_id] = time.time()

    async def close_connection(self, user_id: str) -> None:
        """Close and remove connection for a specific user."""
        # Stop guardian first
        guardian = self._guardian_tasks.pop(user_id, None)
        if guardian is not None and not guardian.done():
            guardian.cancel()
            try:
                await guardian
            except asyncio.CancelledError:
                pass

        lock = self._get_lock(user_id)
        async with lock:
            client = self._clients.pop(user_id, None)
            self._user_info.pop(user_id, None)
            if client is not None:
                await client.close()
                ws_active_connections.set(len(self._clients))
                logger.info("connection_removed", user_id=user_id)
            # Locks stay: dropping one that a sender holds or awaits would let the
            # next caller create a fresh lock and bypass serialization.

    @property
    def active_count(self) -> int:
        return len(self._clients)

    async def _cleanup_loop(self) -> None:
        """Periodically close connections idle longer than ws_idle_timeout_sec.

        Idle = no send_message() call in the last N seconds.
        Proactive connections (cron reminders) keep their own WS alive via the
        guardian loop, so closing idle ones here is safe — guardian will
        reconnect on next user message.
        """
        idle_timeout = settings.ws_idle_timeout_sec
        interval = settings.ws_cleanup_interval_sec
        logger.info("cleanup_loop_started", idle_timeout_sec=idle_timeout, interval_sec=interval)

        while not self._shutting_down:
            await asyncio.sleep(interval)
            if self._shutting_down:
                break

            await self._close_idle_connections()

        logger.info("cleanup_loop_stopped")

    async def _close_idle_connections(self) -> None:
        """Close connections idle past the timeout, never one with a send in flight."""
        idle_timeout = settings.ws_idle_timeout_sec
        now = time.time()
        idle_users = [
            uid for uid, last in list(self._last_active.items()) if (now - last) > idle_timeout and uid in self._clients
        ]
        for user_id in idle_users:
            send_lock = self._send_locks.get(user_id)
            if send_lock is not None and send_lock.locked():
                continue
            logger.info("closing_idle_connection", user_id=user_id, idle_sec=round(now - self._last_active[user_id]))
            self._last_active.pop(user_id, None)
            await self.close_connection(user_id)

    async def close_all(self) -> None:
        """Close all connections (for graceful shutdown)."""
        self._shutting_down = True

        # Cancel cleanup loop
        if self._cleanup_task is not None and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        self._cleanup_task = None

        # Cancel all guardians
        guardians = list(self._guardian_tasks.values())
        for g in guardians:
            g.cancel()
        if guardians:
            await asyncio.gather(*guardians, return_exceptions=True)
        self._guardian_tasks.clear()

        # Close all clients
        user_ids = list(self._clients.keys())
        for user_id in user_ids:
            client = self._clients.pop(user_id, None)
            if client:
                await client.close()

        self._locks.clear()
        self._send_locks.clear()
        logger.info("all_connections_closed", count=len(user_ids))
