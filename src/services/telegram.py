"""
ClawMux — Telegram Channel Adapter.

Connects to Telegram Bot API using httpx to:
- Poll for incoming messages / topics via getUpdates (Long Polling)
- Route incoming messages to OpenClaw instances
- Send replies, edit streaming answers, and send typing indicators
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import aiofiles
import httpx
import structlog

from src.core.config import settings
from src.services.chat_adapter import BaseChatAdapter, ChannelEvent
from src.services.file_manager import DownloadedFile, save_streamed_file
from src.services.poll_cursor import PollCursorStore

logger = structlog.get_logger(__name__)


class TelegramAdapter(BaseChatAdapter):
    """
    Telegram Bot API adapter implementing BaseChatAdapter.
    """

    def __init__(
        self,
        bot_token: str,
        base_url: str = "https://api.telegram.org",
        cursor_store: PollCursorStore | None = None,
    ) -> None:
        self._token = bot_token
        self._file_url = f"{base_url.rstrip('/')}/file/bot{bot_token}"
        self._api_url = f"{base_url.rstrip('/')}/bot{bot_token}"
        self._http_client = httpx.AsyncClient(timeout=35.0)
        self._running = False
        self._listen_task: asyncio.Task | None = None
        self._last_update_id = 0
        self._cursor_store = cursor_store
        self._worker: asyncio.Task | None = None
        self._bot_id = ""
        self._on_message: Callable[[ChannelEvent], Awaitable[None]] | None = None

    @property
    def name(self) -> str:
        return "telegram"

    @property
    def is_connected(self) -> bool:
        return self._running and bool(self._bot_id)

    def _redact(self, text: str) -> str:
        """Strip the bot token from any text before it reaches the logs.

        httpx exception strings embed the full request URL, which contains
        the token (/bot<token>/method).
        """
        return text.replace(self._token, "***") if self._token else text

    def _check(self, resp: httpx.Response) -> None:
        """raise_for_status with a token-redacted error message."""
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise httpx.HTTPError(self._redact(str(e))) from None

    async def start(
        self,
        on_message: Callable[[ChannelEvent], Awaitable[None]],
    ) -> None:
        """Connect to Telegram Bot API and start long polling for updates."""
        self._on_message = on_message
        self._running = True

        if self._cursor_store is None:
            self._cursor_store = PollCursorStore(self.name)
        self._last_update_id = await self._cursor_store.load()

        # Fetch bot user info to verify token
        try:
            resp = await self._http_client.get(f"{self._api_url}/getMe")
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram getMe failed: {data.get('description')}")
            me = data.get("result", {})
            self._bot_id = str(me.get("id", ""))
            logger.info(
                "telegram_logged_in",
                bot_id=self._bot_id,
                username=me.get("username"),
            )
        except Exception as e:
            logger.error("telegram_login_failed", error=self._redact(str(e)))
            raise

        self._worker = asyncio.create_task(self._cursor_store.worker(on_message), name=f"{self.name}-inbox")
        self._listen_task = asyncio.create_task(
            self._poll_loop(),
            name="telegram-polling",
        )

    async def _poll_loop(self) -> None:
        """Continuously long-poll for updates from Telegram."""
        while self._running:
            try:
                params: dict[str, Any] = {
                    "offset": self._last_update_id + 1,
                    "timeout": 20,
                    "allowed_updates": ["message", "channel_post"],
                }
                resp = await self._http_client.get(
                    f"{self._api_url}/getUpdates",
                    params=params,
                    timeout=30.0,
                )
                if resp.status_code != 200:
                    logger.warning("telegram_poll_error", status_code=resp.status_code)
                    await asyncio.sleep(3)
                    continue

                data = resp.json()
                if not data.get("ok"):
                    await asyncio.sleep(3)
                    continue

                updates = data.get("result", [])
                if updates and self._cursor_store is not None:
                    cursor = self._last_update_id
                    pending = []
                    for item in updates:
                        event_id = int(item.get("update_id", 0))
                        cursor = max(cursor, event_id)
                        parsed = self._parse_event(item)
                        if parsed is not None:
                            pending.append((event_id, parsed))
                    if cursor > self._last_update_id:
                        await self._cursor_store.accept(cursor, pending)
                        self._last_update_id = cursor

            except asyncio.CancelledError:
                break
            except Exception as e:
                if not self._running:
                    break
                logger.error("telegram_poll_exception", error=self._redact(str(e)))
                await asyncio.sleep(5)

    def _parse_event(self, update: dict) -> ChannelEvent | None:
        """Parse incoming Telegram update and dispatch ChannelEvent."""
        message = update.get("message") or update.get("channel_post")
        if not message:
            return None

        from_user = message.get("from", {})
        chat = message.get("chat", {})

        user_id = str(from_user.get("id", ""))
        channel_id = str(chat.get("id", ""))
        text = message.get("text", "") or message.get("caption", "")
        post_id = str(message.get("message_id", ""))

        # Topic support: message_thread_id
        root_id = ""
        if message.get("message_thread_id"):
            root_id = str(message.get("message_thread_id"))

        # In Telegram channel posts, from_user might be missing; fallback to chat.id
        if not user_id and channel_id:
            user_id = channel_id

        # File attachments (documents / photos)
        file_ids = []
        if message.get("document"):
            file_ids.append(message["document"]["file_id"])
        elif message.get("photo"):
            # Pick highest resolution photo
            file_ids.append(message["photo"][-1]["file_id"])

        if not text and not file_ids:
            return None

        event = ChannelEvent(
            provider="telegram",
            user_id=user_id,
            channel_id=channel_id,
            text=text,
            post_id=post_id,
            file_ids=file_ids,
            root_id=root_id,
        )

        return event

    async def download_file_ids(self, file_ids: list[str], uuid: str) -> list[DownloadedFile]:
        results = []
        for file_id in file_ids:
            try:
                response = await self._http_client.get(f"{self._api_url}/getFile", params={"file_id": file_id})
                self._check(response)
                info = response.json().get("result") or {}
                path = info.get("file_path", "")
                if not path or any(part in ("", ".", "..") for part in path.split("/")):
                    continue
                downloaded = await save_streamed_file(
                    self._http_client,
                    f"{self._file_url}/{quote(path)}",
                    os.path.basename(path),
                    uuid,
                    expected_size=int(info.get("file_size") or 0),
                )
                if downloaded:
                    results.append(downloaded)
            except (httpx.HTTPError, OSError, ValueError):
                logger.warning("telegram_download_failed")
        return results

    async def send_reply(self, channel_id: str, message: str, root_id: str = "") -> str:
        """Send message to a chat or topic."""
        body: dict[str, Any] = {
            "chat_id": channel_id,
            "text": message,
        }
        if root_id and root_id.isdigit():
            body["message_thread_id"] = int(root_id)

        try:
            resp = await self._http_client.post(f"{self._api_url}/sendMessage", json=body)
            self._check(resp)
            data = resp.json()
            post_id = str(data.get("result", {}).get("message_id", ""))
            return post_id
        except httpx.HTTPError as e:
            logger.error("telegram_send_reply_error", channel_id=channel_id, error=self._redact(str(e)))
            # Re-raise redacted: the original message embeds the bot-token URL,
            # and upstream handlers log str(exception) too.
            raise httpx.HTTPError(self._redact(str(e))) from None

    async def update_reply(self, post_id: str, message: str, channel_id: str = "") -> None:
        """Edit an existing message for streaming updates."""
        if not post_id or not channel_id:
            return

        body = {
            "chat_id": channel_id,
            "message_id": int(post_id) if post_id.isdigit() else post_id,
            "text": message,
        }
        try:
            resp = await self._http_client.post(f"{self._api_url}/editMessageText", json=body)
            if resp.status_code == 400 and "message is not modified" in resp.json().get("description", "").lower():
                return
            self._check(resp)
            if not resp.json().get("ok"):
                raise httpx.HTTPError("Telegram rejected the edit")
        except httpx.HTTPError as e:
            raise httpx.HTTPError(self._redact(str(e))) from None

    async def send_typing(self, channel_id: str, parent_id: str = "") -> None:
        """Send chat action typing indicator."""
        body: dict[str, Any] = {
            "chat_id": channel_id,
            "action": "typing",
        }
        if parent_id and parent_id.isdigit():
            body["message_thread_id"] = int(parent_id)

        try:
            await self._http_client.post(f"{self._api_url}/sendChatAction", json=body)
        except Exception as e:
            logger.warning("telegram_typing_error", error=self._redact(str(e)))

    async def send_post_with_files(
        self,
        channel_id: str,
        message: str,
        file_ids_or_paths: list[str],
        root_id: str = "",
    ) -> str:
        """Send document files with caption to Telegram chat."""
        last_id = ""
        for item in file_ids_or_paths:
            body: dict[str, Any] = {"chat_id": channel_id, "caption": message}
            if root_id and root_id.isdigit():
                body["message_thread_id"] = int(root_id)
            try:
                if os.path.isabs(item) or os.path.isfile(item):
                    limit = settings.attachment_max_size_mb * 1024 * 1024
                    try:
                        async with aiofiles.open(item, "rb") as fh:
                            content = await fh.read(limit + 1)
                        if len(content) > limit:
                            raise OSError("file too large")
                    except OSError:
                        last_id = await self.send_reply(
                            channel_id, (message + "\n⚠️ Attachment unavailable or too large.").strip(), root_id
                        )
                        message = ""
                        continue
                    resp = await self._http_client.post(
                        f"{self._api_url}/sendDocument",
                        data=body,
                        files={"document": (os.path.basename(item), content)},
                    )
                else:
                    body["document"] = item
                    resp = await self._http_client.post(f"{self._api_url}/sendDocument", json=body)
                self._check(resp)
            except httpx.HTTPError as e:
                raise httpx.HTTPError(self._redact(str(e))) from None
            last_id = str(resp.json().get("result", {}).get("message_id", ""))
            if not last_id:
                raise RuntimeError("Telegram did not confirm the document")
            message = ""

        return last_id

    async def get_or_create_dm_channel(self, user_id: str) -> str:
        """In Telegram, direct message chat ID is identical to the user's telegram user_id."""
        return str(user_id)

    async def stop_receiving(self) -> None:
        self._running = False
        tasks = [task for task in (self._listen_task, self._worker) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self) -> None:
        await self.stop_receiving()
        await self._http_client.aclose()
        logger.info("telegram_stopped")
