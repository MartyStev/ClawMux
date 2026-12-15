"""
ClawMux — Instance Auto-Provisioning Service.

Spawns user-dedicated OpenClaw instances automatically upon first message from an unmapped user.
Drivers supported:
  - 'webhook': Calls external orchestrator endpoint (e.g., Kubernetes/Docker manager)
  - 'mock': Generates an instant local test instance for development/testing
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
import structlog

from src.core.config import settings
from src.services.instance_target import InstanceTargetError, validate_instance_url
from src.services.mapping import (
    DeviceCredentials,
    InstanceInfo,
    InstanceNotFoundError,
    MappingStorage,
    ProvisionCapacityError,
    canonical_user_id,
)

logger = structlog.get_logger(__name__)


class ProvisioningError(Exception):
    """Raised when instance provisioning fails or times out."""

    pass


def _validate_provisioned_target(instance_uuid: str, instance_url: str) -> None:
    """
    Sanitize what the provisioning webhook returns before we trust it.

    Both values are attacker-influenced if the orchestrator is compromised:
    `instance_uuid` becomes a path component under WORKSPACE_BASE_PATH and
    `instance_url` receives our device/gateway tokens over WS.
    """
    try:
        uuid.UUID(instance_uuid)
    except ValueError as e:
        raise ProvisioningError(f"Provisioning returned invalid instance_uuid: {instance_uuid!r}") from e

    try:
        validate_instance_url(instance_url)
    except InstanceTargetError as e:
        raise ProvisioningError(str(e)) from e


def is_provisioning_allowed(provider: str, user_id: str) -> bool:
    """PROVISIONING_ALLOWLIST: comma-separated 'provider:user_id' or 'provider:*'; empty = everyone."""
    entries = [e.strip() for e in settings.provisioning_allowlist.split(",") if e.strip()]
    if not entries:
        return True
    provider = provider.strip().lower()
    for entry in entries:
        entry_provider, _, entry_user = entry.partition(":")
        if entry_provider.strip().lower() == provider and entry_user.strip() in ("*", user_id):
            return True
    return False


@dataclass
class _IdentityLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class InstanceProvisioner:
    """
    Manages lazy auto-provisioning of OpenClaw instances.
    """

    def __init__(self, mapping: MappingStorage) -> None:
        self.mapping = mapping
        self._identity_locks: dict[str, _IdentityLock] = {}

    @asynccontextmanager
    async def _identity_lock(self, key: str) -> AsyncIterator[None]:
        entry = self._identity_locks.setdefault(key, _IdentityLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                self._identity_locks.pop(key, None)

    async def provision_instance(
        self,
        provider: str,
        user_id: str,
    ) -> InstanceInfo:
        """
        Auto-provision an OpenClaw instance for an unmapped user and record in DB.

        Calls for the same identity are serialized in this process and re-check the
        mapping once they hold the lock, so a burst of first messages spawns a
        single container instead of one per message.
        """
        provider = provider.strip().lower()
        try:
            key = canonical_user_id(provider, user_id)
        except ValueError as exc:
            raise ProvisioningError("Invalid provisioning identity") from exc
        async with self._identity_lock(key):
            try:
                return await self.mapping.get_instance_by_identity(provider, user_id, fresh=True)
            except InstanceNotFoundError:
                pass
            try:
                async with self.mapping.reserve_provisioning(key, settings.provisioning_max_instances) as owner:
                    try:
                        return await self.mapping.get_instance_by_identity(provider, user_id, fresh=True)
                    except InstanceNotFoundError:
                        return await self._provision_unlocked(provider, user_id, owner)
            except ProvisionCapacityError as exc:
                # The last slot may have been used by a replica provisioning this same user.
                try:
                    return await self.mapping.get_instance_by_identity(provider, user_id, fresh=True)
                except InstanceNotFoundError:
                    raise ProvisioningError(str(exc)) from exc

    async def _provision_unlocked(
        self,
        provider: str,
        user_id: str,
        owner: str,
    ) -> InstanceInfo:
        logger.info(
            "auto_provisioning_started",
            provider=provider,
            user_id=user_id,
            driver=settings.provisioning_driver,
        )

        driver = settings.provisioning_driver.lower().strip()
        if driver == "mock":
            info, instance_uuid = await self._provision_mock(provider, user_id)
            role = None
            workspace_seeded = False
        elif driver == "webhook":
            info, instance_uuid, role, workspace_seeded = await self._provision_webhook(provider, user_id)
        else:
            raise ProvisioningError(f"Unsupported provisioning driver: {driver}")

        # Never trust the driver's answer: uuid becomes a path component and
        # instance_url receives our credentials over WS.
        _validate_provisioned_target(instance_uuid, info.instance_url)

        # Preserve a role template already seeded by the orchestrator.
        # Other webhook implementations still receive the default template.
        if not workspace_seeded:
            await self._seed_workspace_template(
                instance_uuid=instance_uuid,
                provider=provider,
                user_id=user_id,
            )

        # Bind the provisioned instance in database mapping
        return await self.mapping.bind_user_instance(
            provider=provider,
            provider_user_id=user_id,
            instance_uuid=instance_uuid,
            instance_url=info.instance_url,
            credentials=info.credentials,
            role=role or "user",
            reservation=owner,
        )

    async def _provision_mock(
        self,
        provider: str,
        user_id: str,
    ) -> tuple[InstanceInfo, str]:
        """Generate mock instance info instantly for testing."""
        inst_uuid = str(uuid.uuid4())
        mock_info = InstanceInfo(
            instance_url="ws://localhost:18789/ws",
            credentials=DeviceCredentials(
                device_id=f"dev-mock-{user_id[:8]}",
                public_key_b64="mock-public-key-b64",
                private_key_b64="mock-private-key-b64",
                device_token="mock-device-token",
                gateway_token="mock-gateway-token",
            ),
        )
        return mock_info, inst_uuid

    async def _provision_webhook(
        self,
        provider: str,
        user_id: str,
    ) -> tuple[InstanceInfo, str, str | None, bool]:
        """Call external orchestrator HTTP endpoint to provision a container/pod."""
        if not settings.provisioning_webhook_url:
            raise ProvisioningError("PROVISIONING_WEBHOOK_URL is not configured")

        identity = canonical_user_id(provider, user_id)
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, f"clawmux:provision:{identity}")),
        }
        if settings.provisioning_webhook_token:
            headers["Authorization"] = f"Bearer {settings.provisioning_webhook_token}"

        payload = {
            "provider": provider,
            "provider_user_id": user_id,
            "app_user_id": identity,
        }

        try:
            async with httpx.AsyncClient(timeout=float(settings.provisioning_timeout_sec)) as client:
                resp = await client.post(
                    settings.provisioning_webhook_url,
                    json=payload,
                    headers=headers,
                )
                resp.raise_for_status()
                data = resp.json()

                instance_uuid = data.get("instance_uuid") or str(uuid.uuid4())
                instance_url = data.get("instance_url")
                creds_raw = data.get("credentials", {})

                if not instance_url:
                    raise ProvisioningError("Webhook payload missing 'instance_url'")

                credentials = DeviceCredentials(
                    device_id=creds_raw.get("device_id", ""),
                    public_key_b64=creds_raw.get("public_key_b64", ""),
                    private_key_b64=creds_raw.get("private_key_b64", ""),
                    device_token=creds_raw.get("device_token", ""),
                    gateway_token=creds_raw.get("gateway_token", ""),
                )
                return (
                    InstanceInfo(instance_url=instance_url, credentials=credentials),
                    instance_uuid,
                    data.get("role"),
                    data.get("workspace_seeded") is True,
                )

        except Exception as e:
            logger.error("provisioning_webhook_failed", provider=provider, user_id=user_id, error=str(e))
            raise ProvisioningError(f"Failed to provision instance via webhook: {e}") from e

    async def _seed_workspace_template(
        self,
        instance_uuid: str,
        provider: str,
        user_id: str,
    ) -> None:
        """
        Copy default workspace template files into the instance workspace folder,
        substituting {{USER_ID}}, {{UUID}}, {{PROVIDER}} placeholders.
        """
        import os
        import shutil

        template_dir = settings.workspace_template_path
        if not os.path.exists(template_dir):
            raise ProvisioningError("Workspace template directory is missing")

        dest_dir = os.path.join(settings.workspace_base_path, instance_uuid, "workspace")
        try:
            await asyncio.to_thread(os.makedirs, dest_dir, exist_ok=True)

            def copy_and_substitute(src_root: str, dst_root: str) -> None:
                for root, _dirs, files in os.walk(src_root):
                    rel_path = os.path.relpath(root, src_root)
                    target_dir = os.path.join(dst_root, rel_path) if rel_path != "." else dst_root
                    os.makedirs(target_dir, exist_ok=True)

                    for file in files:
                        src_file = os.path.join(root, file)
                        dst_file = os.path.join(target_dir, file)

                        try:
                            with open(src_file, encoding="utf-8") as f:
                                content = f.read()
                            content = (
                                content.replace("{{USER_ID}}", user_id)
                                .replace("{{UUID}}", instance_uuid)
                                .replace("{{PROVIDER}}", provider)
                            )
                            with open(dst_file, "w", encoding="utf-8") as f:
                                f.write(content)
                        except UnicodeDecodeError:
                            shutil.copy2(src_file, dst_file)

            await asyncio.to_thread(copy_and_substitute, template_dir, dest_dir)
            logger.info("workspace_template_seeded", instance_uuid=instance_uuid, dest_dir=dest_dir)
        except Exception as e:
            logger.error("workspace_template_seed_failed", instance_uuid=instance_uuid, error=str(e))
            raise ProvisioningError("Could not initialize the workspace template") from e
