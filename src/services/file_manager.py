"""
ClawMux — File Manager.

Handles bidirectional file transfer between Mattermost and OpenClaw
via shared Docker volume mounted at WORKSPACE_BASE_PATH.

Route A (Mattermost → OpenClaw):
  Downloads files from Mattermost API and saves them to the user's
  workspace/downloads/ folder, accessible inside the OpenClaw container.

Route B (OpenClaw → Mattermost):
  Reads files from the user's workspace/output/ folder (written by the
  OpenClaw agent) and uploads them to Mattermost as post attachments.
"""

import asyncio
import os
import re
from dataclasses import dataclass

import aiofiles
import httpx
import structlog

from src.core.config import settings

log = structlog.get_logger(__name__)

# Only these instance subdirectories may be sent to chats. Everything else under
# the OpenClaw root (openclaw.json, paired.json, device keys, tokens) is secret.
_OUTBOUND_DIRS = ("workspace/output", "canvas/documents")

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


# ── Data classes ───────────────────────────────────────────────────────────────


@dataclass
class DownloadedFile:
    """A file downloaded from Mattermost and saved to the shared volume."""

    filename: str  # "report.pdf"
    host_path: str  # "/configs/<UUID>/workspace/downloads/report.pdf"
    container_path: str  # "/home/node/.openclaw/workspace/downloads/report.pdf"
    size_bytes: int
    mime_type: str  # "application/pdf"


# ── Helper functions ───────────────────────────────────────────────────────────


def extract_uuid_from_instance_url(instance_url: str) -> str | None:
    """Extract UUID from an OpenClaw instance URL (e.g. http://host/<uuid>/...)."""
    m = _UUID_RE.search(instance_url)
    return m.group(0) if m else None


def workspace_uuid(instance_uuid: str, instance_url: str) -> str | None:
    if instance_uuid:
        return instance_uuid if _UUID_RE.fullmatch(instance_uuid) else None
    return extract_uuid_from_instance_url(instance_url)


def container_path_to_host(container_path: str, uuid: str) -> str:
    """
    Convert an absolute path inside the OpenClaw container to the
    corresponding host path accessible through the shared volume.

    The result is guaranteed to stay inside one of `_OUTBOUND_DIRS` under
    `{workspace_base_path}/{uuid}/`: the path is taken from agent-controlled
    replies (mediaUrls), so `..` segments, symlink escapes and paths to the
    instance's own secrets must not reach a chat. Returns "" when rejected.

    Example:
      /home/node/.openclaw/workspace/output/report.xlsx
      → /configs/<UUID>/workspace/output/report.xlsx

      /home/node/.openclaw/canvas/documents/kazan_may_2025/index.html
      → /configs/<UUID>/canvas/documents/kazan_may_2025/index.html
    """
    openclaw_root = "/home/node/.openclaw/"
    if not container_path.startswith(openclaw_root):
        log.warning(
            "container_path_outside_openclaw_root",
            container_path=container_path,
            openclaw_root=openclaw_root,
        )
        return ""
    relative = container_path[len(openclaw_root) :]  # e.g. workspace/output/report.xlsx
    base = f"{settings.workspace_base_path}/{uuid}"
    candidate = os.path.normpath(os.path.join(base, relative))

    # 1) Lexical containment: normpath collapses any "../" traversal, and the
    #    result must sit inside an allowlisted outbound directory.
    allowed_roots = [os.path.join(base, d) for d in _OUTBOUND_DIRS]
    if not any(candidate.startswith(root + os.sep) for root in allowed_roots):
        log.warning("container_path_not_allowed", container_path=container_path, uuid=uuid)
        return ""

    # 2) Symlink containment: resolve what exists on disk (the agent may have
    #    created a symlink inside its own workspace pointing elsewhere, even
    #    inside the allowlisted dir). realpath() on non-existing tails simply
    #    keeps the lexical path.
    resolved = os.path.realpath(candidate)
    if not any(resolved.startswith(os.path.realpath(root) + os.sep) for root in allowed_roots):
        log.warning("container_path_symlink_rejected", container_path=container_path, uuid=uuid)
        return ""

    return candidate


def build_attachment_context(files: list[DownloadedFile]) -> str:
    """
    Build a system context string listing downloaded file paths.
    This is appended to the user's message before sending to OpenClaw (Route A).
    """
    if not files:
        return ""
    lines = [f"- `{f.filename}` ({f.mime_type}, {f.size_bytes // 1024} KB) → `{f.container_path}`" for f in files]
    return (
        "\n\n[SYSTEM: the user attached one or more files. "
        "They are available to read at the following paths:]\n" + "\n".join(lines)
    )


def sanitize_filename(name: str, fallback: str) -> str:
    """
    Sanitize a filename to prevent path traversal and remove dangerous characters.
    """
    if not name:
        return fallback
    # Normalize slashes and extract base name only
    clean = os.path.basename(name.replace("\\", "/"))
    # Remove control chars and null bytes
    clean = re.sub(r"[\x00-\x1f\x7f]", "", clean)
    # Strip leading dots and spaces to prevent hidden files or root traversal
    clean = clean.lstrip(". ")
    if not clean:
        return fallback
    return clean


async def save_streamed_file(
    client: httpx.AsyncClient,
    url: str,
    filename: str,
    uuid: str,
    *,
    headers: dict[str, str] | None = None,
    expected_size: int = 0,
) -> DownloadedFile | None:
    """
    Download a single file from an absolute URL into `<workspace_base>/<uuid>/workspace/downloads/`.

    Shared by non-Mattermost adapters (e.g. Teams) that fetch attachments with
    their own HTTP client. Applies the same guards as FileManager:
    ATTACHMENT_MAX_SIZE_MB limit, filename sanitizing, collision suffix, 0666 mode.
    Returns None when the file is missing, too large, or rejected.
    """
    max_bytes = settings.attachment_max_size_mb * 1024 * 1024
    if expected_size > max_bytes:
        log.warning(
            "attachment_too_large",
            filename=filename,
            size_mb=round(expected_size / (1024 * 1024), 1),
            limit_mb=settings.attachment_max_size_mb,
        )
        return None

    host_dir = await asyncio.to_thread(safe_downloads_dir, uuid)
    if host_dir is None:
        return None

    name = sanitize_filename(filename, fallback=f"file_{uuid[:8] or 'anon'}")
    host_path = ""
    written = 0
    content_type = "application/octet-stream"
    try:
        async with client.stream("GET", url, headers=headers or {}) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", content_type)
            fd, name, host_path = await asyncio.to_thread(_create_exclusive, host_dir, name)
            async with aiofiles.open(fd, "wb") as f:
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    await f.write(chunk)
                    written += len(chunk)
                    if written > max_bytes:
                        raise _StreamTooLarge(name)
    except _StreamTooLarge:
        await asyncio.to_thread(_unlink_quietly, host_path)
        log.warning(
            "attachment_too_large",
            filename=name,
            size_mb=round(written / (1024 * 1024), 1),
            limit_mb=settings.attachment_max_size_mb,
        )
        return None
    except httpx.HTTPError as e:
        await asyncio.to_thread(_unlink_quietly, host_path)
        log.warning("attachment_stream_download_error", filename=name, error_type=type(e).__name__)
        return None

    container_path = f"{settings.container_workspace_root}/downloads/{name}"
    log.info("attachment_downloaded", filename=name, size_bytes=written, mime_type=content_type, host_path=host_path)
    return DownloadedFile(
        filename=name,
        host_path=host_path,
        container_path=container_path,
        size_bytes=written,
        mime_type=content_type,
    )


def safe_downloads_dir(uuid: str) -> str | None:
    """
    Return the tenant's downloads directory, creating it if needed.

    The agent controls its own workspace, so `workspace/downloads` may have been
    replaced with a symlink into another tenant's tree (or this tenant's config
    dir). The directory is accepted only when it resolves to exactly
    `<realpath(base)>/<uuid>/workspace/downloads`.
    """
    host_dir = f"{settings.workspace_base_path}/{uuid}/workspace/downloads"
    expected = os.path.join(os.path.realpath(f"{settings.workspace_base_path}/{uuid}"), "workspace", "downloads")
    try:
        os.makedirs(host_dir, exist_ok=True)
    except OSError as e:
        log.warning("downloads_dir_unavailable", uuid=uuid, error=str(e))
        return None
    if os.path.realpath(host_dir) != expected:
        log.warning("downloads_dir_symlink_rejected", uuid=uuid)
        return None
    return host_dir


def _create_exclusive(host_dir: str, name: str) -> tuple[int, str, str]:
    """
    Atomically create a new file in host_dir and return (fd, name, path).

    O_EXCL|O_NOFOLLOW makes an existing name (including a dangling symlink)
    fail instead of being followed, so a collision gets a random suffix and a
    planted link can never redirect the write.
    """
    import uuid as _uuid

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    base, ext = os.path.splitext(name)
    candidate = name
    for _ in range(8):
        path = os.path.join(host_dir, candidate)
        try:
            fd = os.open(path, flags, 0o666)
        except FileExistsError:
            candidate = f"{base}_{_uuid.uuid4().hex[:6]}{ext}"
            continue
        try:
            os.fchmod(fd, settings.attachment_file_mode_bits)
        except OSError:
            os.close(fd)
            raise
        return fd, candidate, path
    raise FileExistsError(f"could not allocate a free filename for {name}")


class _StreamTooLarge(Exception):
    """Internal signal: streamed body exceeded ATTACHMENT_MAX_SIZE_MB."""


def _unlink_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ── FileManager ────────────────────────────────────────────────────────────────


class FileManager:
    """
    Manages file transfers between Mattermost and OpenClaw via shared volume.
    """

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._http_client = http_client
        self._log = log.bind(component="FileManager")

    # ── Route A: Mattermost → OpenClaw ────────────────────────────────────────

    async def download_attachments(
        self,
        file_ids: list[str],
        uuid: str,
    ) -> list[DownloadedFile]:
        """
        Download files from Mattermost and save them to workspace/downloads/.
        Skips files that exceed ATTACHMENT_MAX_SIZE_MB.
        Directories are created automatically on first write.
        """
        if not file_ids:
            return []

        host_dir = await asyncio.to_thread(safe_downloads_dir, uuid)
        if host_dir is None:
            return []

        results: list[DownloadedFile] = []
        max_bytes = settings.attachment_max_size_mb * 1024 * 1024

        for file_id in file_ids:
            try:
                downloaded = await self._download_one(file_id, host_dir, max_bytes)
                if downloaded:
                    results.append(downloaded)
            except httpx.HTTPError as e:
                self._log.warning(
                    "attachment_download_error",
                    file_id=file_id,
                    error=str(e),
                )

        return results

    async def _download_one(
        self,
        file_id: str,
        host_dir: str,
        max_bytes: int,
    ) -> DownloadedFile | None:
        """Download a single file by Mattermost file_id."""
        # Fetch file metadata first to check size and get filename
        resp = await self._http_client.get(f"/files/{file_id}/info")
        resp.raise_for_status()
        meta = resp.json()
        raw_name: str = meta.get("name") or file_id
        filename = sanitize_filename(raw_name, fallback=file_id)
        size_bytes: int = int(meta.get("size", 0))
        mime_type: str = meta.get("mime_type", "application/octet-stream")

        if size_bytes > max_bytes:
            self._log.warning(
                "attachment_too_large",
                filename=filename,
                size_mb=round(size_bytes / (1024 * 1024), 1),
                limit_mb=settings.attachment_max_size_mb,
            )
            return None

        # Download binary content directly to disk via stream. The filename is
        # claimed atomically (never follows planted symlinks) once the response is OK.
        host_path = ""
        try:
            async with self._http_client.stream("GET", f"/files/{file_id}") as response:
                response.raise_for_status()
                fd, filename, host_path = await asyncio.to_thread(_create_exclusive, host_dir, filename)
                async with aiofiles.open(fd, "wb") as f:
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        await f.write(chunk)
        except httpx.HTTPError:
            await asyncio.to_thread(_unlink_quietly, host_path)
            raise

        container_path = f"{settings.container_workspace_root}/downloads/{filename}"

        self._log.info(
            "attachment_downloaded",
            filename=filename,
            size_bytes=size_bytes,
            mime_type=mime_type,
            host_path=host_path,
        )

        return DownloadedFile(
            filename=filename,
            host_path=host_path,
            container_path=container_path,
            size_bytes=size_bytes,
            mime_type=mime_type,
        )

    # ── Route B: OpenClaw → Mattermost ────────────────────────────────────────

    async def upload_to_mattermost(
        self,
        host_path: str,
        channel_id: str,
    ) -> str | None:
        """
        Upload a file from the shared volume to Mattermost.
        Returns the Mattermost file_id on success, None on failure.
        """
        if not await asyncio.to_thread(os.path.isfile, host_path):
            self._log.warning("upload_file_not_found", host_path=host_path)
            return None

        file_size = await asyncio.to_thread(os.path.getsize, host_path)
        max_bytes = settings.attachment_max_size_mb * 1024 * 1024
        if file_size > max_bytes:
            self._log.warning(
                "upload_file_too_large",
                host_path=host_path,
                size_mb=round(file_size / (1024 * 1024), 1),
                limit_mb=settings.attachment_max_size_mb,
            )
            return None

        filename = os.path.basename(host_path)
        try:
            async with aiofiles.open(host_path, "rb") as fh:
                content = await fh.read()

            resp = await self._http_client.post(
                "/files", data={"channel_id": channel_id}, files={"files": (filename, content)}
            )
            resp.raise_for_status()
            result = resp.json()
            file_id: str = result["file_infos"][0]["id"]
            self._log.info(
                "attachment_uploaded",
                filename=filename,
                file_id=file_id,
                channel_id=channel_id,
            )
            return file_id
        except httpx.HTTPError as e:
            self._log.error(
                "attachment_upload_error",
                host_path=host_path,
                error=str(e),
            )
            return None
