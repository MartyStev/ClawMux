"""
ClawMux — Microsoft Teams Channel Adapter.

Connects to Microsoft Bot Framework / Azure Bot Service REST API to:
- Obtain OAuth2 bearer tokens via login.microsoftonline.com
- Send activities (replies) to conversations
- Update existing activities (for streaming answers)
- Send typing activities
"""

import asyncio
import mimetypes
import os
import time
import uuid as uuidlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from src.core.config import settings
from src.services.chat_adapter import BaseChatAdapter, ChannelEvent
from src.services.file_manager import DownloadedFile, save_streamed_file
from src.services.teams_auth import is_allowed_download_url, is_allowed_service_url

logger = structlog.get_logger(__name__)

# Bound for the conversation → serviceUrl map; long-lived bots see a steady
# stream of new conversation ids, so evict least recently used entries.
_MAX_SERVICE_URLS = 10000

# Bot Framework contentTypes that carry a downloadable file reference.
_FILE_CONTENT_TYPES = {"reference", "application/vnd.microsoft.teams.file.download.info"}

# Teams file-consent contentTypes (outbound uploads, personal chat scope).
_CONTENT_TYPE_FILE_CONSENT = "application/vnd.microsoft.teams.card.file.consent"
_CONTENT_TYPE_FILE_INFO = "application/vnd.microsoft.teams.card.file.info"

# Pending outbound uploads expire if the user never taps "Accept".
_PENDING_UPLOAD_TTL_SEC = 3600
_MAX_PENDING_UPLOADS = 1000


@dataclass
class _PendingUpload:
    """A file waiting for the user to accept the Teams FileConsentCard."""

    conversation_id: str
    host_path: str
    filename: str
    text: str
    root_id: str
    created_at: float


def parse_incoming_attachments(activity: dict) -> list[dict]:
    """
    Extract downloadable file attachments from a raw Bot Framework activity.

    Returns the original attachment dicts (id, name, contentType, content...)
    for rich-cards-free file uploads. Images and files arrive as
    contentType="reference" (personal chat) or
    "application/vnd.microsoft.teams.file.download.info" (shared/channel),
    both carrying content.downloadUrl. Rich cards and unknown payloads are
    ignored — they have nothing to download.
    """
    result: list[dict] = []
    for att in activity.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        content_type = str(att.get("contentType") or "")
        if content_type.startswith("application/vnd.microsoft.card"):
            continue
        raw_content = att.get("content")
        content = raw_content if isinstance(raw_content, dict) else {}
        has_download = bool(content.get("downloadUrl") or att.get("contentUrl"))
        if content_type in _FILE_CONTENT_TYPES or has_download:
            result.append(att)
    return result


def _attachment_filename(att: dict, index: int) -> str:
    """Best-effort human filename for an attachment, with a content-based extension."""
    raw_content = att.get("content")
    content = raw_content if isinstance(raw_content, dict) else {}
    name = str(att.get("name") or content.get("uniqueId") or f"teams_file_{index + 1}")
    if "." not in name.rsplit("/", 1)[-1]:
        ext = str(content.get("fileType") or "").lstrip(".")
        if ext:
            name = f"{name}.{ext}"
    return name


class TeamsAdapter(BaseChatAdapter):
    """
    Microsoft Teams Bot adapter implementing BaseChatAdapter.
    """

    def __init__(
        self,
        app_id: str,
        app_password: str,
        oauth_url: str = "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token",
    ) -> None:
        self._app_id = app_id.strip()
        self._app_password = app_password.strip()
        self._oauth_url = oauth_url
        self._http_client = httpx.AsyncClient(timeout=30.0)
        self._access_token = ""
        self._token_expires_at = 0.0
        self._running = False
        self._service_urls: OrderedDict[str, str] = OrderedDict()  # conversation_id -> serviceUrl (LRU-bounded)
        self._pending_uploads: dict[str, _PendingUpload] = {}  # upload_id -> file awaiting consent
        self._on_message: Callable[[ChannelEvent], Awaitable[None]] | None = None

    @property
    def name(self) -> str:
        return "teams"

    @property
    def is_connected(self) -> bool:
        return self._running and bool(self._app_id)

    async def start(
        self,
        on_message: Callable[[ChannelEvent], Awaitable[None]],
    ) -> None:
        """Initialize adapter and pre-warm OAuth token."""
        self._on_message = on_message
        self._running = True

        if self._app_id and self._app_password:
            try:
                await self._get_access_token()
                logger.info("teams_adapter_authenticated", app_id=self._app_id)
            except Exception as e:
                logger.warning("teams_auth_warning", error=str(e))

    async def stop(self) -> None:
        """Stop adapter and close HTTP client."""
        self._running = False
        await self._http_client.aclose()
        logger.info("teams_adapter_stopped")

    async def _get_access_token(self) -> str:
        """Fetch or return cached OAuth2 client credentials token."""
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        data = {
            "grant_type": "client_credentials",
            "client_id": self._app_id,
            "client_secret": self._app_password,
            "scope": "https://api.botframework.com/.default",
        }
        resp = await self._http_client.post(self._oauth_url, data=data)
        resp.raise_for_status()
        token_info = resp.json()
        self._access_token = token_info.get("access_token", "")
        expires_in = int(token_info.get("expires_in", 3600))
        self._token_expires_at = now + expires_in
        return self._access_token

    def register_service_url(self, conversation_id: str, service_url: str) -> None:
        """Record the serviceUrl received in the incoming activity.

        Only whitelisted HTTPS Bot Framework hosts are accepted — this value
        becomes the base URL for outbound calls carrying our OAuth Bearer token.
        """
        if not is_allowed_service_url(service_url):
            logger.error(
                "teams_service_url_not_whitelisted",
                conversation_id=conversation_id,
                service_url=service_url[:120],
            )
            return
        self._service_urls[conversation_id] = service_url.rstrip("/")
        self._service_urls.move_to_end(conversation_id)
        while len(self._service_urls) > _MAX_SERVICE_URLS:
            self._service_urls.popitem(last=False)

    def get_service_url(self, conversation_id: str) -> str:
        url = self._service_urls.get(conversation_id)
        if url is None:
            return "https://smba.trafficmanager.net/teams"
        self._service_urls.move_to_end(conversation_id)
        return url

    async def send_reply(self, channel_id: str, message: str, root_id: str = "") -> str:
        """Send a reply activity to a Teams conversation."""
        activity: dict[str, Any] = {
            "type": "message",
            "text": message,
        }
        if root_id:
            activity["replyToId"] = root_id
        return await self._post_activity(channel_id, activity)

    async def send_post_with_files(
        self,
        channel_id: str,
        message: str,
        file_ids_or_paths: list[str],
        root_id: str = "",
    ) -> str:
        """
        Send a message with file attachments to Teams.

        Teams only lets a bot deliver files into a personal chat through the
        file-consent flow: we post a FileConsentCard per file, the user accepts,
        Azure hands us a one-time uploadUrl, we PUT the bytes there and finally
        post a file.info card so the file renders in the chat. Until consent is
        granted nothing is uploaded, so the returned id identifies the card.
        """
        paths = [p for p in file_ids_or_paths if p]
        if not paths:
            return await self.send_reply(channel_id=channel_id, message=message, root_id=root_id)

        last_id = ""
        for idx, host_path in enumerate(paths):
            last_id = await self._send_consent_card(
                channel_id,
                # Only the first card repeats the caption — avoids N copies.
                message if idx == 0 else "",
                host_path,
                root_id,
            )
        return last_id

    async def _send_consent_card(self, channel_id: str, message: str, host_path: str, root_id: str) -> str:
        filename = os.path.basename(host_path) or "file"

        if not await asyncio.to_thread(os.path.isfile, host_path):
            logger.warning("teams_upload_file_not_found", host_path=host_path)
            return await self.send_reply(channel_id, f"⚠️ File `{filename}` is no longer available.", root_id)

        size = await asyncio.to_thread(os.path.getsize, host_path)
        max_bytes = settings.attachment_max_size_mb * 1024 * 1024
        if size > max_bytes:
            logger.warning("teams_upload_too_large", host_path=host_path, size_mb=round(size / 1024 / 1024, 1))
            return await self.send_reply(
                channel_id,
                f"⚠️ `{filename}` is {size / 1024 / 1024:.1f} MB — over the {settings.attachment_max_size_mb} MB limit.",
                root_id,
            )

        upload_id = uuidlib.uuid4().hex
        self._remember_upload(
            upload_id,
            _PendingUpload(
                conversation_id=channel_id,
                host_path=host_path,
                filename=filename,
                text=message,
                root_id=root_id,
                created_at=time.monotonic(),
            ),
        )

        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        activity: dict[str, Any] = {
            "type": "message",
            "attachments": [
                {
                    "contentType": _CONTENT_TYPE_FILE_CONSENT,
                    "name": filename,
                    "content": {
                        "description": message or f"{filename} ({content_type})",
                        "sizeInBytes": size,
                        # Opaque round-trip payload — Teams echoes it back on accept.
                        "acceptContext": {"upload_id": upload_id},
                        "declineContext": {"upload_id": upload_id},
                    },
                }
            ],
        }
        if message:
            activity["text"] = message
        if root_id:
            activity["replyToId"] = root_id
        return await self._post_activity(channel_id, activity)

    async def _post_activity(self, channel_id: str, activity: dict[str, Any]) -> str:
        """Send an arbitrary activity to the conversation; returns its id ("" on failure)."""
        try:
            token = await self._get_access_token()
            service_url = self.get_service_url(channel_id)
            url = f"{service_url}/v3/conversations/{channel_id}/activities"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            resp = await self._http_client.post(url, json=activity, headers=headers)
            resp.raise_for_status()
            return str(resp.json().get("id") or "")
        except Exception as e:
            logger.error("teams_post_activity_error", error=str(e), conversation_id=channel_id)
            return ""

    def _remember_upload(self, upload_id: str, upload: _PendingUpload) -> None:
        """Store a pending consent upload, pruning expired/overflow entries."""
        now = time.monotonic()
        for stale in [k for k, v in self._pending_uploads.items() if now - v.created_at > _PENDING_UPLOAD_TTL_SEC]:
            self._pending_uploads.pop(stale, None)
        self._pending_uploads[upload_id] = upload
        while len(self._pending_uploads) > _MAX_PENDING_UPLOADS:
            oldest = min(self._pending_uploads.items(), key=lambda kv: kv[1].created_at)[0]
            self._pending_uploads.pop(oldest, None)

    async def handle_file_consent(self, value: dict[str, Any], conversation_id: str) -> dict[str, Any]:
        """
        Handle a `fileConsent/invoke` activity from Teams (public entry point
        for the webhook; runs after the user accepts or declines a card).

        On accept: upload the pending file bytes to the one-time OneDrive
        uploadUrl (HTTP PUT with Content-Range) and post a file.info card so
        the file renders in the chat. On decline: drop the pending upload.
        """
        action = str(value.get("action") or "").lower()
        raw_context = value.get("context")
        context = raw_context if isinstance(raw_context, dict) else {}
        upload_id = str(context.get("upload_id") or "")
        upload = self._pending_uploads.get(upload_id)
        if upload is not None and upload.conversation_id != conversation_id:
            # Another conversation must not trigger (or cancel) this upload.
            logger.warning(
                "teams_file_consent_conversation_mismatch",
                conversation_id=conversation_id,
                upload_id=upload_id,
            )
            upload = None
        elif upload is not None:
            self._pending_uploads.pop(upload_id, None)

        if action != "accept":
            logger.info("teams_file_consent_declined", conversation_id=conversation_id, upload_id=upload_id)
            if upload:
                await self.send_reply(conversation_id, f"🚫 `{upload.filename}` was not sent.")
            return {"status": 200}

        if upload is None:
            # Bot restarted or the card expired — nothing to upload any more.
            logger.warning("teams_file_consent_unknown_upload", conversation_id=conversation_id, upload_id=upload_id)
            await self.send_reply(conversation_id, "⚠️ That download request expired. Please ask me again.")
            return {"status": 200}

        raw_upload_info = value.get("uploadInfo")
        upload_info = raw_upload_info if isinstance(raw_upload_info, dict) else {}
        upload_url = str(upload_info.get("uploadUrl") or "")
        if not is_allowed_download_url(upload_url):
            logger.error("teams_upload_url_rejected", conversation_id=conversation_id, upload_url=upload_url[:120])
            await self.send_reply(conversation_id, f"❌ Cannot upload `{upload.filename}`: unsafe upload URL.")
            return {"status": 200}

        try:
            body = await asyncio.to_thread(self._read_file_bounded, upload.host_path)
            resp = await self._http_client.put(
                upload_url,
                content=body,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(body)),
                    "Content-Range": f"bytes 0-{len(body) - 1}/{len(body)}",
                },
            )
            if resp.status_code not in (200, 201):
                logger.warning("teams_upload_failed", status=resp.status_code, conversation_id=conversation_id)
                await self.send_reply(conversation_id, f"❌ Upload of `{upload.filename}` failed. Please try again.")
                return {"status": 200}
        except (OSError, httpx.HTTPError) as e:
            logger.error("teams_upload_error", error=str(e), conversation_id=conversation_id)
            await self.send_reply(conversation_id, f"❌ Upload of `{upload.filename}` failed. Please try again.")
            return {"status": 200}

        activity: dict[str, Any] = {
            "type": "message",
            "text": upload.text or f"📎 {upload.filename}",
            "attachments": [
                {
                    "contentType": _CONTENT_TYPE_FILE_INFO,
                    "name": str(upload_info.get("name") or upload.filename),
                    "contentUrl": str(upload_info.get("contentUrl") or ""),
                    "content": {
                        "uniqueId": str(upload_info.get("uniqueId") or ""),
                        "fileType": str(upload_info.get("fileType") or ""),
                    },
                }
            ],
        }
        if upload.root_id:
            activity["replyToId"] = upload.root_id
        await self._post_activity(upload.conversation_id, activity)
        logger.info("teams_file_sent", conversation_id=conversation_id, filename=upload.filename[:80])
        return {"status": 200}

    @staticmethod
    def _read_file_bounded(host_path: str) -> bytes:
        """Read an outbound file, refusing anything over ATTACHMENT_MAX_SIZE_MB."""
        max_bytes = settings.attachment_max_size_mb * 1024 * 1024
        if os.path.getsize(host_path) > max_bytes:
            raise OSError(f"file exceeds {settings.attachment_max_size_mb} MB limit")
        with open(host_path, "rb") as fh:
            return fh.read()

    async def update_reply(self, post_id: str, message: str, channel_id: str = "") -> None:
        """Update an existing activity for streaming text."""
        if not post_id or not channel_id:
            return
        try:
            token = await self._get_access_token()
            service_url = self.get_service_url(channel_id)
            url = f"{service_url}/v3/conversations/{channel_id}/activities/{post_id}"

            activity = {
                "type": "message",
                "text": message,
            }
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            resp = await self._http_client.put(url, json=activity, headers=headers)
            resp.raise_for_status()
        except Exception as e:
            logger.debug("teams_update_reply_error", error=str(e), activity_id=post_id)

    async def send_typing(self, channel_id: str, parent_id: str = "") -> None:
        """Send a typing activity."""
        try:
            token = await self._get_access_token()
            service_url = self.get_service_url(channel_id)
            url = f"{service_url}/v3/conversations/{channel_id}/activities"
            activity = {"type": "typing"}
            headers = {"Authorization": f"Bearer {token}"}
            await self._http_client.post(url, json=activity, headers=headers)
        except Exception:
            pass

    async def get_or_create_dm_channel(self, user_id: str) -> str:
        return user_id

    # ── Inbound file downloads ─────────────────────────────────────────────

    async def download_attachments(
        self,
        attachments: list[dict],
        conversation_id: str,
        uuid: str,
    ) -> list[DownloadedFile]:
        """
        Download file attachments from a Teams activity into the user's
        workspace/downloads/ folder on the shared volume.

        Resolution order per attachment:
          1. content.downloadUrl — personal uploads and channel files;
             authenticated with the scoped content.accessToken when present,
             otherwise with the bot token (activities are JWT-verified, so the
             URL originates from Bot Framework, not the user).
          2. Connector API — GET {serviceUrl}/v3/attachments/{attId} →
             attachmentUrl / originalBaseUrl, else the binary views/original
             endpoint; always against the whitelisted serviceUrl host with the
             bot token.

        Oversized or failed files are skipped; returns successfully saved files.
        """
        results: list[DownloadedFile] = []
        for i, att in enumerate(attachments):
            try:
                downloaded = await self._download_one_attachment(att, conversation_id, uuid, i)
                if downloaded:
                    results.append(downloaded)
            except httpx.HTTPError as e:
                logger.warning("teams_attachment_error", error=str(e), index=i)
        return results

    async def _download_one_attachment(
        self,
        att: dict,
        conversation_id: str,
        uuid: str,
        index: int,
    ) -> DownloadedFile | None:
        raw_content = att.get("content")
        content = raw_content if isinstance(raw_content, dict) else {}
        filename = _attachment_filename(att, index)
        expected_size = _int_or_zero(content.get("fileSize") or att.get("size"))

        if expected_size > settings.attachment_max_size_mb * 1024 * 1024:
            # Skip before authenticating — the file can never be stored.
            logger.warning(
                "attachment_too_large",
                filename=filename[:80],
                size_mb=round(expected_size / (1024 * 1024), 1),
                limit_mb=settings.attachment_max_size_mb,
            )
            return None

        download_url = str(content.get("downloadUrl") or "")
        if download_url.startswith("https://"):
            if not is_allowed_download_url(download_url):
                logger.warning("teams_download_url_rejected", url=download_url[:120])
                return None
            token = str(content.get("accessToken") or "")
            headers: dict[str, str] = {}
            if token:
                headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
            elif is_allowed_service_url(download_url):
                headers["Authorization"] = f"Bearer {await self._get_access_token()}"
            return await save_streamed_file(
                self._http_client,
                download_url,
                filename,
                uuid,
                headers=headers,
                expected_size=expected_size,
            )

        att_id = str(att.get("id") or "")
        if att_id and conversation_id:
            return await self._download_via_connector(att_id, conversation_id, uuid, filename, expected_size)
        logger.warning("teams_attachment_not_downloadable", name=filename[:80])
        return None

    async def _download_via_connector(
        self,
        att_id: str,
        conversation_id: str,
        uuid: str,
        filename: str,
        expected_size: int,
    ) -> DownloadedFile | None:
        """Fetch a stateful bot upload through the whitelisted connector serviceUrl.

        GET {serviceUrl}/v3/attachments/{attId} returns AttachmentInfo — prefer
        its attachmentUrl / originalBaseUrl/views/original; otherwise stream the
        documented binary view endpoint directly.
        """
        token = await self._get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        service_url = self.get_service_url(conversation_id)
        base = f"{service_url}/v3/attachments/{att_id}"

        download_url = ""
        try:
            resp = await self._http_client.get(base, headers=headers)
            if resp.status_code == 200:
                info = resp.json()
                data = info.get("attachment") if isinstance(info.get("attachment"), dict) else info
                attachment_url = str(data.get("attachmentUrl") or "")
                original_base = str(data.get("originalBaseUrl") or "")
                if attachment_url.startswith("https://"):
                    download_url = attachment_url
                elif original_base.startswith("https://"):
                    download_url = f"{original_base.rstrip('/')}/views/original"
                if download_url and not is_allowed_download_url(download_url):
                    logger.warning("teams_download_url_rejected", url=download_url[:120])
                    return None
        except (httpx.HTTPError, ValueError) as e:
            logger.debug("teams_attachment_info_error", attachment_id=att_id, error=str(e))

        if not download_url:
            download_url = f"{base}/views/original"
        if not is_allowed_service_url(download_url):
            headers = {}
        return await save_streamed_file(
            self._http_client, download_url, filename, uuid, headers=headers, expected_size=expected_size
        )


def _int_or_zero(value: object) -> int:
    try:
        return max(int(str(value)), 0)
    except ValueError:
        return 0
