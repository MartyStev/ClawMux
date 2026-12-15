"""
ClawMux — Router Core.

The central orchestrator:
  1. Receive Mattermost event → resolve user → send to OpenClaw → reply to Mattermost
  2. Receive proactive OpenClaw message → look up last known channel → push to Mattermost

The router stores a user_id → channel_id mapping updated on every incoming message.
This enables delivering proactive OpenClaw messages (reminders, alerts) even when
the user has not sent a message recently.
"""

import asyncio
import random
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import structlog
from sqlalchemy.exc import SQLAlchemyError

from src.core.config import settings
from src.services.chat_adapter import BaseChatAdapter, ChannelEvent, ProviderRegistry
from src.services.dify_client import DifyClient
from src.services.file_manager import (
    FileManager,
    build_attachment_context,
    container_path_to_host,
    workspace_uuid,
)
from src.services.mapping import (
    DEFAULT_PROVIDER,
    InstanceInfo,
    InstanceNotFoundError,
    MappingStorage,
)
from src.services.provisioner import InstanceProvisioner, is_provisioning_allowed
from src.services.ws_manager import WSConnectionManager
from src.utils.metrics import messages_total, request_duration, ws_errors_total

logger = structlog.get_logger(__name__)

# Status phrases shown while an answer is being generated
_THINKING_PHRASES = (
    "💭 Thinking...",
    "✍️ Writing an answer...",
    "🧠 Processing...",
    "🔍 Reviewing the request...",
    "⚙️ Working...",
    "⏳ One moment...",
    "🤓 Remembering...",
    "📚 Looking for information...",
    "✨ Creating a response...",
    "📝 Formulating a reply...",
    "🤖 Gears are turning...",
    "💡 Gathering ideas...",
    "🧩 Putting the pieces together...",
    "🚀 Preparing the answer...",
    "🧐 Analyzing...",
)


class StreamUpdater:
    """
    Throttles streaming updates to chat platform APIs to avoid rate limits.
    """

    def __init__(self, adapter: Any, post_id: str, channel_id: str = "", interval: float = 0.8):
        self.adapter = adapter
        self.post_id = post_id
        self.channel_id = channel_id
        self.interval = interval
        self._last_update = 0.0
        self._finished = False
        self._lock = asyncio.Lock()

    async def on_stream(self, text: str) -> None:
        if self._finished or not self.post_id or not text.strip():
            return
        now = time.monotonic()
        if now - self._last_update < self.interval:
            return

        async with self._lock:
            if self._finished or now - self._last_update < self.interval:
                return
            self._last_update = now
            try:
                if self.channel_id:
                    await self.adapter.update_reply(self.post_id, text, channel_id=self.channel_id)
                else:
                    await self.adapter.update_reply(self.post_id, text)
            except Exception:
                pass

    async def finish(self) -> None:
        # Wait for the last in-flight edit and suppress queued partials.
        self._finished = True
        async with self._lock:
            pass


class Router:
    """
    Core multi-channel routing logic: Chat event ↔ OpenClaw instance.
    """

    def __init__(
        self,
        mapping: MappingStorage,
        ws_manager: WSConnectionManager,
        mattermost: Any | None = None,
        providers: ProviderRegistry | None = None,
    ):
        self.mapping = mapping
        self.ws_manager = ws_manager

        if providers is not None:
            self.providers = providers
        else:
            self.providers = ProviderRegistry()

        if mattermost is not None:
            self.mattermost = mattermost
            if not self.providers.is_registered("mattermost"):
                self.providers.register(mattermost)
        else:
            self.mattermost = self.providers.get("mattermost")

        mm_http = getattr(self.mattermost, "_http_client", None)
        self.file_manager = FileManager(http_client=mm_http) if mm_http else None

        self.provisioner = InstanceProvisioner(mapping=self.mapping)
        limit = settings.max_concurrent_messages
        self._inflight: asyncio.Semaphore | None = asyncio.Semaphore(limit) if limit > 0 else None
        # Dify fallback — active only when DIFY_API_KEY is configured
        self._dify: DifyClient | None = (
            DifyClient(
                base_url=settings.dify_base_url,
                api_key=settings.dify_api_key,
                timeout_sec=settings.dify_timeout_sec,
            )
            if settings.dify_api_key
            else None
        )

    def get_adapter(self, provider: str) -> BaseChatAdapter | None:
        adapter = self.providers.get(provider)
        if adapter is None:
            if provider == DEFAULT_PROVIDER or not provider:
                return self.mattermost
        return adapter

    @staticmethod
    def _identity_key(provider: str, provider_user_id: str) -> str:
        return f"{provider}:{provider_user_id}"

    async def _revalidate_cached_info(self, identity_key: str, event: ChannelEvent, log) -> InstanceInfo | None:
        """
        Return the instance for a user that already has a live WS connection,
        or None when the normal lookup must run.

        The manager checks the binding again under its send lock. A lookup failure
        cannot authorize a workspace write or dispatch to a stale connection.
        """
        cached = self.ws_manager.get_cached_info(identity_key)
        if cached is None:
            return None
        try:
            fresh: InstanceInfo | None = await self.mapping.get_instance_by_identity(
                event.provider, event.user_id, fresh=True
            )
        except InstanceNotFoundError:
            fresh = None
        except (SQLAlchemyError, OSError) as e:
            log.warning("mapping_revalidation_failed", error=str(e))
            raise
        if fresh != cached:
            log.info("cached_connection_invalidated", reason="rebound" if fresh else "revoked")
            await self.ws_manager.close_connection(identity_key)
        return fresh

    @asynccontextmanager
    async def _capacity(self) -> AsyncIterator[None]:
        """Bound concurrently processed messages (MAX_CONCURRENT_MESSAGES); extras wait their turn."""
        if self._inflight is None:
            yield
            return
        if self._inflight.locked():
            logger.warning("message_waiting_for_capacity", limit=settings.max_concurrent_messages)
        async with self._inflight:
            yield

    async def handle_event(self, event: ChannelEvent) -> None:
        async with self._capacity():
            await self._process_event(event)

    async def _process_event(self, event: ChannelEvent) -> None:
        """
        Process an incoming chat message from any supported provider.

        Flow:
          1. Update user → channel mapping
          2. Look up user's OpenClaw instance (revalidate / auto-provision / fallback)
          3. Download attachments, send the message via the persistent WS connection
          4. Reply via the corresponding channel adapter
        """
        identity_key = self._identity_key(event.provider, event.user_id)
        root_id = getattr(event, "root_id", "")
        adapter = self.get_adapter(event.provider)
        if not adapter:
            logger.error("no_adapter_for_provider", provider=event.provider)
            return

        log = logger.bind(
            provider=event.provider,
            user_id=identity_key,
            provider_user_id=event.user_id,
            channel_id=event.channel_id,
            post_id=event.post_id,
            root_id=root_id,
        )

        # Always update channel mapping so proactive messages know where to go
        await self._remember_channel(identity_key, event.provider, event.user_id, event.channel_id)

        info = await self._resolve_instance(event, adapter, identity_key, root_id, log)
        if info is None:
            return  # the user was already answered (unmapped, Dify fallback or provisioning failure)
        log = log.bind(instance_url=info.instance_url)

        message_text = await self._with_attachments(event, adapter, info, log)
        if not message_text.strip() and (event.file_ids or event.attachments):
            return

        placeholder_id = ""
        try:
            placeholder_id = await adapter.send_reply(
                event.channel_id, random.choice(_THINKING_PHRASES), root_id=root_id
            )
        except Exception as e:
            log.warning("failed_to_create_placeholder", error=str(e))

        typing_task = asyncio.create_task(
            self._typing_loop(adapter, event.channel_id, parent_id=root_id),
            name=f"typing-{identity_key[:32]}",
        )

        streamer = StreamUpdater(adapter, placeholder_id, channel_id=event.channel_id) if placeholder_id else None
        _t_start = time.monotonic()
        answered = False

        try:
            log.info("routing_message", session_key=f"{event.provider}:chan:{event.channel_id}")
            response, media_paths = await self.ws_manager.send_message(
                user_id=identity_key,
                info=info,
                message=message_text,
                session_key=f"{event.provider}:chan:{event.channel_id}",
                on_stream=streamer.on_stream if streamer else None,
                idempotency_key=event.delivery_key or None,
                reply_channel=event.channel_id,
            )

            if streamer:
                await streamer.finish()
            if response or media_paths:
                files = await self._outbound_files(event, info, media_paths)
                if len(files) < len(media_paths):
                    response = (response + "\n⚠️ Some attachments are unavailable.").strip()
                if not response.strip():
                    response = "📎 File attached."
                answered = True  # from here on the placeholder may already hold the answer
                await self._deliver_response(adapter, event, root_id, placeholder_id, response, files, log)
                messages_total.labels(status="success").inc()
            else:
                log.warning("empty_response_from_openclaw")
                messages_total.labels(status="empty").inc()
                await self._finish_placeholder(
                    adapter, event, root_id, placeholder_id, "⚠️ No response was generated. Please try again."
                )

        except Exception as e:
            if streamer:
                await streamer.finish()
            log.error("routing_error", error=str(e))
            messages_total.labels(status="error").inc()
            ws_errors_total.labels(error_type="routing_error").inc()
            await self._finish_placeholder(
                adapter,
                event,
                root_id,
                "" if answered else placeholder_id,
                "❌ An error occurred while processing the request. Please try again later.",
            )
        finally:
            typing_task.cancel()
            request_duration.observe(time.monotonic() - _t_start)

    @staticmethod
    async def _edit_reply(adapter: Any, event: ChannelEvent, post_id: str, text: str) -> None:
        """Edit a message; Mattermost addresses posts by id alone, other providers also need the channel."""
        if event.provider == "mattermost":
            await adapter.update_reply(post_id, text)
        else:
            await adapter.update_reply(post_id, text, channel_id=event.channel_id)

    async def _finish_placeholder(
        self, adapter: Any, event: ChannelEvent, root_id: str, placeholder_id: str, text: str
    ) -> None:
        """Turn the 'thinking' placeholder into a final message, or post one when it cannot be edited."""
        if placeholder_id:
            try:
                await self._edit_reply(adapter, event, placeholder_id, text)
                return
            except Exception as e:
                logger.warning("placeholder_edit_failed", error=str(e), channel_id=event.channel_id)
        if await adapter.send_reply(event.channel_id, text, root_id=root_id) == "":
            raise RuntimeError("Provider did not confirm delivery")

    async def _resolve_instance(
        self, event: ChannelEvent, adapter: Any, identity_key: str, root_id: str, log: Any
    ) -> InstanceInfo | None:
        """
        The user's OpenClaw instance, or None after the user was told why there is none.

        Order: live connection (revalidated against the mapping) → mapping lookup →
        auto-provisioning (if enabled and allowed) → Dify fallback → "not assigned" notice.
        """
        info = await self._revalidate_cached_info(identity_key, event, log)
        if info is not None:
            return info
        try:
            if event.file_ids or event.attachments:
                return await self.mapping.get_instance_by_identity(event.provider, event.user_id, fresh=True)
            return await self.mapping.get_instance_by_identity(event.provider, event.user_id)
        except InstanceNotFoundError:
            log.warning("user_not_mapped")

        if settings.enable_auto_provisioning and is_provisioning_allowed(event.provider, event.user_id):
            return await self._provision_for(event, adapter, root_id, log)

        messages_total.labels(status="unmapped").inc()
        if self._dify is not None:
            await self._handle_dify_fallback(event, log)
        else:
            await adapter.send_reply(
                event.channel_id,
                "⚠️ No OpenClaw instance is assigned to your account. Please contact the administrator.",
                root_id=root_id,
            )
        return None

    async def _provision_for(self, event: ChannelEvent, adapter: Any, root_id: str, log: Any) -> InstanceInfo | None:
        try:
            placeholder_id = await adapter.send_reply(
                event.channel_id,
                "⏳ Initializing your personal OpenClaw workspace...",
                root_id=root_id,
            )
            info = await self.provisioner.provision_instance(provider=event.provider, user_id=event.user_id)
            log.bind(instance_url=info.instance_url).info("auto_provisioning_success")
            if placeholder_id:
                await self._edit_reply(adapter, event, placeholder_id, "✅ Workspace ready! Processing your message...")
            return info
        except Exception as e:
            log.error("auto_provisioning_failed", error=str(e))
            messages_total.labels(status="provisioning_failed").inc()
            if self._dify is not None:
                await self._handle_dify_fallback(event, log)
            else:
                await adapter.send_reply(
                    event.channel_id,
                    "❌ Failed to initialize your workspace. Please try again later or contact the administrator.",
                    root_id=root_id,
                )
            return None

    async def _with_attachments(self, event: ChannelEvent, adapter: Any, info: InstanceInfo, log: Any) -> str:
        """Route A: download attachments to the shared volume and append their paths to the message."""
        message_text = event.text
        downloaded: list = []
        adapter_download = getattr(adapter, "download_attachments", None)
        if event.file_ids or event.attachments:
            uuid = workspace_uuid(info.instance_uuid, info.instance_url)
            if uuid:
                try:
                    if event.attachments and callable(adapter_download):
                        # Provider-native attachments (e.g. Teams downloadUrl)
                        downloaded = await adapter_download(event.attachments, event.channel_id, uuid)
                    elif event.provider == "telegram" and event.file_ids:
                        downloaded = await adapter.download_file_ids(event.file_ids, uuid)
                    elif event.provider == "mattermost" and event.file_ids and self.file_manager:
                        # Mattermost file ids fetched via the MM API client
                        downloaded = await self.file_manager.download_attachments(event.file_ids, uuid)
                except (OSError, httpx.HTTPError) as e:
                    log.warning("attachment_download_failed", error=str(e))
            else:
                log.warning("attachment_uuid_not_found", instance_url=info.instance_url)
        if len(downloaded) < len(event.attachments or event.file_ids):
            await adapter.send_reply(
                event.channel_id,
                "⚠️ Some attachments could not be downloaded or are unsupported in this chat.",
                root_id=event.root_id,
            )
        if downloaded:
            attachment_context = build_attachment_context(downloaded)
            if attachment_context:
                if not message_text.strip():
                    message_text = "User attached file(s) without text."
                message_text += attachment_context
        return message_text

    async def _outbound_files(self, event: ChannelEvent, info: InstanceInfo, media_paths: list[str]) -> list[str]:
        """Route B: map agent-produced container paths to files the adapter can send (ids or host paths)."""
        if not media_paths:
            return []
        uuid = workspace_uuid(info.instance_uuid, info.instance_url)
        if not uuid:
            return []
        files: list[str] = []
        for container_path in media_paths:
            host_path = container_path_to_host(container_path, uuid)
            if not host_path:
                continue
            if event.provider == "mattermost":
                if self.file_manager is None:
                    continue
                file_id = await self.file_manager.upload_to_mattermost(host_path, event.channel_id)
                if file_id:
                    files.append(file_id)
            else:
                files.append(host_path)
        return files

    async def _deliver_response(
        self,
        adapter: Any,
        event: ChannelEvent,
        root_id: str,
        placeholder_id: str,
        response: str,
        files: list[str],
        log: Any,
    ) -> None:
        """Replace the placeholder with the answer (or post it), attaching files when there are any."""
        if placeholder_id or not files:
            await self._finish_placeholder(adapter, event, root_id, placeholder_id, response)
        if files:
            posted = await adapter.send_post_with_files(
                channel_id=event.channel_id,
                message="" if placeholder_id else response,
                file_ids_or_paths=files,
                root_id=root_id,
            )
            if posted == "":
                raise RuntimeError("Provider did not confirm file delivery")
        log.info("response_delivered", response_len=len(response), file_count=len(files))

    async def _remember_channel(self, identity_key: str, provider: str, provider_user_id: str, channel_id: str) -> None:
        """The conditional upsert is atomic even when another replica changed the channel."""
        try:
            await self.mapping.remember_channel(provider, provider_user_id, channel_id)
        except Exception as e:
            logger.warning(
                "channel_persist_failed",
                provider=provider,
                user_id=identity_key,
                error=str(e),
            )
            return

    async def _typing_loop(self, adapter: Any, channel_id: str, parent_id: str = "") -> None:
        """Send 'typing...' every 4s until cancelled."""
        try:
            while True:
                if hasattr(adapter, "send_typing"):
                    await adapter.send_typing(channel_id, parent_id=parent_id)
                await asyncio.sleep(4)
        except asyncio.CancelledError:
            pass

    async def _handle_dify_fallback(
        self,
        event: ChannelEvent,
        log,
        adapter: Any | None = None,
    ) -> None:
        """
        Route a message to Dify when the user has no OpenClaw instance.
        """
        if adapter is None:
            adapter = self.get_adapter(event.provider)
        if not adapter:
            log.error("no_adapter_for_dify_fallback", provider=event.provider)
            return

        log.info("dify_fallback_routing")
        identity_key = self._identity_key(event.provider, event.user_id)
        root_id = getattr(event, "root_id", "")

        thinking_phrases = [
            "💭 Thinking...",
            "✍️ Writing an answer...",
            "🧠 Processing...",
            "🔍 Reviewing the request...",
            "⚙️ Working...",
            "⏳ One moment...",
            "📚 Looking for information...",
            "🚀 Preparing the answer...",
        ]
        placeholder_text = random.choice(thinking_phrases)
        placeholder_id = ""
        try:
            placeholder_id = await adapter.send_reply(event.channel_id, placeholder_text, root_id=root_id)
        except Exception as e:
            log.warning("dify_fallback_placeholder_failed", error=str(e))

        typing_task = asyncio.create_task(
            self._typing_loop(adapter, event.channel_id, parent_id=root_id),
            name=f"typing-dify-{identity_key[:32]}",
        )

        streamer = StreamUpdater(adapter, placeholder_id, channel_id=event.channel_id) if placeholder_id else None
        _t_start = time.monotonic()
        try:
            response = await self._dify.chat(  # type: ignore[union-attr]
                user_id=identity_key,
                message=event.text,
                on_stream=streamer.on_stream if streamer else None,
            )

            if streamer:
                await streamer.finish()
            await self._finish_placeholder(
                adapter,
                event,
                root_id,
                placeholder_id,
                response or "❌ Unable to get a response. Please try again later.",
            )
            messages_total.labels(status="dify_fallback" if response else "dify_fallback_empty").inc()
        except Exception as e:
            if streamer:
                await streamer.finish()
            log.error("dify_fallback_error", error=str(e))
            messages_total.labels(status="dify_fallback_error").inc()
            await self._finish_placeholder(
                adapter,
                event,
                root_id,
                placeholder_id,
                "❌ An error occurred while processing the request. Please try again later.",
            )
        finally:
            typing_task.cancel()
            request_duration.observe(time.monotonic() - _t_start)

    async def get_or_create_channel(
        self,
        identity_key: str,
        provider_user_id: str,
        provider: str = DEFAULT_PROVIDER,
    ) -> str:
        """Use shared state on every delivery, including after another replica received an event."""
        try:
            channel_id = await self.mapping.get_channel(provider, provider_user_id)
        except Exception as e:
            logger.warning("channel_lookup_failed", provider=provider, user_id=identity_key, error=str(e))
            return ""
        if channel_id:
            return channel_id

        adapter = self.get_adapter(provider)
        if not adapter:
            logger.warning("provider_delivery_not_supported", provider=provider)
            return ""
        channel_id = await adapter.get_or_create_dm_channel(provider_user_id)
        if channel_id:
            await self._remember_channel(identity_key, provider, provider_user_id, channel_id)
        return channel_id or ""

    async def trigger_message(
        self,
        user_id: str,
        info: InstanceInfo,
        text: str,
        session_key: str | None = None,
        provider: str = DEFAULT_PROVIDER,
        external_user_id: str | None = None,
    ) -> None:
        async with self._capacity():
            if external_user_id is not None:
                user_id, info = await self.mapping.get_instance_by_external_id(external_user_id, provider, fresh=True)
            await self._process_trigger(user_id, info, text, session_key, provider)

    async def _process_trigger(
        self,
        user_id: str,
        info: InstanceInfo,
        text: str,
        session_key: str | None,
        provider: str,
    ) -> None:
        """
        Handle a message triggered by the Control-Plane API.
        """
        identity_key = self._identity_key(provider, user_id)
        log = logger.bind(provider=provider, user_id=identity_key, provider_user_id=user_id)
        channel_id = await self.get_or_create_channel(identity_key, user_id, provider)
        adapter = self.get_adapter(provider)

        if not session_key:
            session_key = f"{provider}:chan:{channel_id}" if channel_id else "agent:main:main"

        log = log.bind(channel_id=channel_id, session_key=session_key)

        _t_start = time.monotonic()
        try:
            log.info("triggering_message")
            response, media_paths = await self.ws_manager.send_message(
                user_id=identity_key,
                info=info,
                message=text,
                session_key=session_key,
                on_stream=None,
                reply_channel=channel_id,
            )

            if response or media_paths:
                if not channel_id or not adapter:
                    log.warning("trigger_no_delivery_channel")
                    return
                event = ChannelEvent(user_id, channel_id, text, "", provider=provider)
                files = await self._outbound_files(event, info, media_paths)
                if len(files) < len(media_paths):
                    response = (response + "\n⚠️ Some attachments are unavailable.").strip()
                await self._deliver_response(adapter, event, "", "", response or "📎 File attached.", files, log)
            else:
                log.warning("empty_response_from_openclaw_trigger")

        except Exception as e:
            log.error("trigger_routing_error", error=str(e))
            if channel_id and adapter:
                await adapter.send_reply(
                    channel_id,
                    "❌ An error occurred while executing the background task.",
                )
        finally:
            request_duration.observe(time.monotonic() - _t_start)

    async def handle_proactive(
        self,
        user_id: str,
        text: str,
        provider: str = DEFAULT_PROVIDER,
        channel_id: str = "",
        external_user_id: str | None = None,
    ) -> None:
        """Deliver a notification to the resolved provider identity."""
        if external_user_id is not None:
            user_id, _ = await self.mapping.get_instance_by_external_id(external_user_id, provider, fresh=True)
        identity_key = self._identity_key(provider, user_id)
        provider_user_id = user_id
        log = logger.bind(
            provider=provider,
            user_id=identity_key,
            provider_user_id=provider_user_id,
        )

        adapter = self.get_adapter(provider)
        if not adapter:
            log.warning("proactive_no_adapter", provider=provider)
            return

        channel_id = channel_id or await self.get_or_create_channel(
            identity_key,
            provider_user_id,
            provider,
        )
        if not channel_id:
            log.warning("proactive_no_channel_known_and_dm_failed", text_preview=text[:80])
            return

        if not text:
            log.warning("proactive_empty_text")
            return

        try:
            await adapter.send_reply(channel_id, text)
            log.info("proactive_delivered", channel_id=channel_id, text_len=len(text))
        except Exception as e:
            log.error("proactive_delivery_error", error=str(e))
