"""
ClawMux — Mapping Storage.

Provides lookup:
  provider_user_id + provider → (instance_url, device_credentials)
  external_user_id + provider → provider_user_id + instance info
  provider_user_id + provider → last known channel (proactive delivery)

Reads from tables: instance, app_user, user_identity, user_instance, user_channel.

The instance lookups are cached per-process, but every entry is tagged with the
global `mapping_state.version`. Mutations (bind_user_instance) bump that version
in the same transaction, so stale entries are reloaded on the next read in ANY
replica — cache invalidation no longer depends on the writing process.
"""

import asyncio
import hashlib
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.exc import IntegrityError

from src.core.config import settings
from src.core.database import async_session_factory, dialect_insert
from src.core.models import (
    PROVIDERS,
    AppUser,
    Instance,
    MappingState,
    ProvisionReservation,
    UserChannel,
    UserIdentity,
    UserInstance,
)

logger = structlog.get_logger(__name__)
DEFAULT_PROVIDER = "mattermost"
SUPPORTED_PROVIDERS = set(PROVIDERS)

_MAX_CACHE_ENTRIES = 1000


class InstanceNotFoundError(Exception):
    """Raised when no OpenClaw instance is mapped for a user."""

    def __init__(self, identifier: str):
        self.identifier = identifier
        super().__init__(f"No OpenClaw instance found for {identifier!r}")


class ProvisionCapacityError(Exception):
    """No provisioning slot is available."""


def canonical_user_id(provider: str, user_id: str) -> str:
    """Preserve existing short identifiers and keep longer provider identities within VARCHAR(64)."""
    if provider not in SUPPORTED_PROVIDERS or not user_id or len(user_id) > 128:
        raise ValueError("Invalid provider or provider user ID")
    identity = f"{provider}:{user_id}"
    return identity if len(identity) <= 64 else hashlib.sha256(identity.encode()).hexdigest()


class MappingConflictError(Exception):
    """Raised when a bind would take over or collide with another user's mapping."""


class UnsupportedProviderError(Exception):
    """Raised when a provider is not yet supported by routing logic."""

    def __init__(self, provider: str):
        self.provider = provider
        super().__init__(f"Unsupported provider: {provider!r}")


@dataclass(slots=True, frozen=True)
class DeviceCredentials:
    """Credentials needed to authenticate with an OpenClaw instance."""

    device_id: str
    public_key_b64: str
    private_key_b64: str
    device_token: str
    gateway_token: str


@dataclass(slots=True, frozen=True)
class InstanceInfo:
    """Result from mapping lookup: URL + credentials."""

    instance_url: str
    credentials: DeviceCredentials
    instance_uuid: str = ""


# cache entry: (global mapping version, expiry epoch, value)
_CacheValue = tuple[int, float, object]


class MappingStorage:
    """Reads user → instance mapping from PostgreSQL (3NF schema)."""

    def __init__(self) -> None:
        self._identity_cache: OrderedDict[tuple[str, str], _CacheValue] = OrderedDict()
        self._external_id_cache: OrderedDict[tuple[str, str], _CacheValue] = OrderedDict()
        self._clock: Callable[[], float] = time.monotonic
        self._version_state: tuple[int, float] | None = None  # (version, read at)

    @staticmethod
    def _validate_provider(provider: str) -> str:
        normalized = provider.strip().lower()
        if normalized not in SUPPORTED_PROVIDERS:
            raise UnsupportedProviderError(provider)
        return normalized

    # ── Cache internals ────────────────────────────────────────────

    @staticmethod
    def _state_upsert(session, *, mode: str):
        """INSERT ... ON CONFLICT statement for the mapping_state singleton.

        mode: 'bump' — version = version + 1; 'noop' — create only if absent.
        """
        table: Any = MappingState.__table__
        stmt = dialect_insert(session, table).values(id=1, version=1)
        if mode == "bump":
            stmt = stmt.on_conflict_do_update(
                index_elements=["id"],
                set_={"version": table.c.version + 1, "updated_at": func.now()},
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
        return stmt

    async def _cache_version(self, session) -> int:
        """Current global mapping-cache version (creates the singleton row lazily)."""
        version = await session.scalar(select(MappingState.version).where(MappingState.id == 1))
        if version is None:
            await session.execute(self._state_upsert(session, mode="noop"))
            version = await session.scalar(select(MappingState.version).where(MappingState.id == 1))
        return int(version)

    async def _version(self) -> int:
        """Global mapping version, re-read from the DB at most every MAPPING_VERSION_TTL_SEC."""
        ttl = settings.mapping_version_ttl_sec
        state = self._version_state
        if state is not None and ttl > 0 and self._clock() - state[1] < ttl:
            return state[0]
        async with async_session_factory() as session:
            version = await self._cache_version(session)
        self._version_state = (version, self._clock())
        return version

    def _cache_get(self, cache: OrderedDict, key: tuple, version: int) -> object | None:
        entry = cache.get(key)
        if entry is None:
            return None
        cached_version, expires_at, value = entry
        if time.monotonic() > expires_at or cached_version != version:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return value

    def _cache_put(self, cache: OrderedDict, key: tuple, version: int, value: object) -> None:
        cache[key] = (version, time.monotonic() + settings.mapping_cache_ttl_sec, value)
        cache.move_to_end(key)
        while len(cache) > _MAX_CACHE_ENTRIES:
            cache.popitem(last=False)

    async def _bump_version(self, session) -> None:
        """Atomically increment the global cache version inside the caller's transaction."""
        await session.execute(self._state_upsert(session, mode="bump"))

    # ── Lookups ────────────────────────────────────────────────────

    async def get_instance(self, user_id: str) -> InstanceInfo:
        """
        Get instance info for Mattermost user ID (current default provider).

        Raises:
            InstanceNotFoundError: if no active assignment exists.
        """
        return await self.get_instance_by_identity(DEFAULT_PROVIDER, user_id)

    async def get_instance_by_identity(
        self,
        provider: str,
        provider_user_id: str,
        *,
        fresh: bool = False,
    ) -> InstanceInfo:
        """
        Get OpenClaw instance by channel identity (provider + provider_user_id).
        """
        provider = self._validate_provider(provider)
        key = (provider, provider_user_id)
        version = await self._version() if not fresh else None
        cached = self._cache_get(self._identity_cache, key, version) if version is not None else None
        if cached is not None:
            return cached  # type: ignore[return-value]

        async with async_session_factory() as session:
            stmt = (
                select(Instance)
                .join(UserInstance, UserInstance.instance_uuid == Instance.instance_uuid)
                .join(UserIdentity, UserIdentity.user_id == UserInstance.user_id)
                .where(UserIdentity.provider == provider)
                .where(UserIdentity.provider_user_id == provider_user_id)
            )
            result = await session.execute(stmt)
            instance = result.scalar_one_or_none()

            if instance is None:
                logger.warning(
                    "instance_not_found_by_identity",
                    provider=provider,
                    provider_user_id=provider_user_id,
                )
                raise InstanceNotFoundError(f"{provider}:{provider_user_id}")
            logger.debug(
                "instance_resolved_by_identity",
                provider=provider,
                provider_user_id=provider_user_id,
                instance_url=instance.instance_url,
            )
            info = InstanceInfo(
                instance_url=instance.instance_url,
                instance_uuid=instance.instance_uuid,
                credentials=DeviceCredentials(
                    device_id=instance.device_id,
                    public_key_b64=instance.public_key_b64,
                    private_key_b64=instance.private_key_b64,
                    device_token=instance.device_token,
                    gateway_token=instance.gateway_token,
                ),
            )
            if version is not None:
                self._cache_put(self._identity_cache, key, version, info)
            return info

    async def get_instance_by_external_id(
        self,
        external_user_id: str,
        provider: str = DEFAULT_PROVIDER,
        *,
        fresh: bool = False,
    ) -> tuple[str, InstanceInfo]:
        """
        Resolve provider user ID + instance by external user ID.

        Raises:
            InstanceNotFoundError: if no mapping exists.
        """
        provider = self._validate_provider(provider)
        key = (external_user_id, provider)
        version = await self._version() if not fresh else None
        cached = self._cache_get(self._external_id_cache, key, version) if version is not None else None
        if cached is not None:
            return cached  # type: ignore[return-value]

        async with async_session_factory() as session:
            stmt = (
                select(AppUser.id, UserIdentity.provider_user_id, Instance)
                .join(UserIdentity, UserIdentity.user_id == AppUser.id)
                .join(UserInstance, UserInstance.user_id == AppUser.id)
                .join(Instance, Instance.instance_uuid == UserInstance.instance_uuid)
                .where(AppUser.external_user_id == external_user_id)
                .where(UserIdentity.provider == provider)
            )
            result = await session.execute(stmt)
            row = result.one_or_none()

            if row is None:
                logger.warning(
                    "instance_not_found_by_external_id",
                    external_user_id=external_user_id,
                    provider=provider,
                )
                raise InstanceNotFoundError(f"{provider}:{external_user_id}")

            app_user_id, provider_user_id, instance = row

            logger.debug(
                "instance_resolved_by_external_id",
                external_user_id=external_user_id,
                provider=provider,
                app_user_id=app_user_id,
                provider_user_id=provider_user_id,
                instance_url=instance.instance_url,
            )
            value = (
                provider_user_id,
                InstanceInfo(
                    instance_url=instance.instance_url,
                    instance_uuid=instance.instance_uuid,
                    credentials=DeviceCredentials(
                        device_id=instance.device_id,
                        public_key_b64=instance.public_key_b64,
                        private_key_b64=instance.private_key_b64,
                        device_token=instance.device_token,
                        gateway_token=instance.gateway_token,
                    ),
                ),
            )
            if version is not None:
                self._cache_put(self._external_id_cache, key, version, value)
            return value

    # ── Cache invalidation ─────────────────────────────────────────

    def invalidate_identity_cache(self) -> None:
        """Clear cached identity lookups (local process only)."""
        self._identity_cache.clear()

    def invalidate_external_id_cache(self) -> None:
        """Clear cached external_id lookups (local process only)."""
        self._external_id_cache.clear()

    def invalidate_cache(self) -> None:
        """Clear all internal caches."""
        self.invalidate_identity_cache()
        self.invalidate_external_id_cache()

    async def reload_cache_version(self) -> int:
        """Publish external edits to all replicas, even when the editor did not bump the version."""
        async with async_session_factory() as session, session.begin():
            await self._bump_version(session)
            version = await self._cache_version(session)
        self.invalidate_cache()
        self._version_state = None
        return version

    # ── Channel bookkeeping (proactive delivery) ───────────────────

    async def remember_channel(
        self,
        provider: str,
        provider_user_id: str,
        channel_id: str,
    ) -> None:
        """
        Persist the last known channel for a provider identity.

        One atomic upsert; an unchanged channel is a no-op (no dead tuple, no write
        amplification on the hot path).
        """
        provider = self._validate_provider(provider)
        async with async_session_factory() as session:
            async with session.begin():
                stmt = dialect_insert(session, UserChannel.__table__).values(
                    provider=provider,
                    provider_user_id=provider_user_id,
                    channel_id=channel_id,
                )
                await session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["provider", "provider_user_id"],
                        set_={"channel_id": stmt.excluded.channel_id, "updated_at": func.now()},
                        where=UserChannel.__table__.c.channel_id.is_distinct_from(stmt.excluded.channel_id),
                    )
                )

    async def get_channel(
        self,
        provider: str,
        provider_user_id: str,
    ) -> str | None:
        """Last known channel for a provider identity, or None."""
        provider = self._validate_provider(provider)
        async with async_session_factory() as session:
            return await session.scalar(
                select(UserChannel.channel_id)
                .where(UserChannel.provider == provider)
                .where(UserChannel.provider_user_id == provider_user_id)
            )

    async def count_instances(self) -> int:
        """Number of provisioned instances (used for the provisioning cap)."""
        async with async_session_factory() as session:
            return int(await session.scalar(select(func.count()).select_from(Instance)) or 0)

    @asynccontextmanager
    async def reserve_provisioning(self, user_id: str, cap: int) -> AsyncIterator[str]:
        """Reserve a slot in a short transaction. No DB connection is held during the webhook."""
        reservation = ProvisionReservation
        owner = str(uuid.uuid4())
        lifetime = max(120, settings.provisioning_timeout_sec * 2 + 60)
        deadline = time.monotonic() + lifetime
        while True:
            async with async_session_factory() as session, session.begin():
                if session.get_bind().dialect.name == "postgresql":
                    await session.execute(select(func.pg_advisory_xact_lock(727275)))
                now = int(time.time())
                await session.execute(delete(reservation).where(reservation.expires_at <= now))
                values = select(literal(user_id), literal(owner), literal(now + lifetime))
                if cap > 0:
                    used = select(func.count()).select_from(Instance).scalar_subquery()
                    reserved = select(func.count()).select_from(reservation).scalar_subquery()
                    values = values.where(used + reserved < cap)
                stmt = (
                    dialect_insert(session, reservation.__table__)
                    .from_select(["user_id", "owner", "expires_at"], values)
                    .on_conflict_do_nothing()
                    .returning(reservation.owner)
                )
                acquired = await session.scalar(stmt)
                busy = not acquired and await session.get(reservation, user_id) is not None
            if acquired:
                break
            if not busy or time.monotonic() >= deadline:
                raise ProvisionCapacityError("Provisioning capacity reached")
            await asyncio.sleep(0.2)
        try:
            yield owner
        finally:
            async with async_session_factory() as session, session.begin():
                await session.execute(
                    delete(reservation).where(reservation.user_id == user_id, reservation.owner == owner)
                )

    # ── Mutations ──────────────────────────────────────────────────

    async def bind_user_instance(
        self,
        provider: str,
        provider_user_id: str,
        instance_uuid: str,
        instance_url: str,
        credentials: DeviceCredentials,
        external_user_id: str | None = None,
        role: str | None = "user",
        reservation: str | None = None,
    ) -> InstanceInfo:
        """
        Create or update AppUser, UserIdentity, Instance, and UserInstance in 3NF DB schema.
        Bumps the global cache version so every replica reloads on next read.

        Idempotent and race-safe: every write is an INSERT ... ON CONFLICT (and, on
        Postgres, serialized per user by an advisory lock), so concurrent calls for the
        same user converge instead of failing. Raises MappingConflictError instead of
        taking over an instance bound to another user, or reusing an identity or
        external_user_id that belongs to another user.
        """
        provider = self._validate_provider(provider)
        app_user_id = canonical_user_id(provider, provider_user_id)
        ext_user_id = external_user_id or app_user_id
        instance_cols = {
            "instance_url": instance_url,
            "device_id": credentials.device_id,
            "public_key_b64": credentials.public_key_b64,
            "private_key_b64": credentials.private_key_b64,
            "device_token": credentials.device_token,
            "gateway_token": credentials.gateway_token,
        }

        async with async_session_factory() as session:
            try:
                async with session.begin():
                    if session.get_bind().dialect.name == "postgresql":
                        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(app_user_id))))

                    if reservation is not None:
                        claimed = await session.scalar(
                            delete(ProvisionReservation)
                            .where(
                                ProvisionReservation.user_id == app_user_id, ProvisionReservation.owner == reservation
                            )
                            .returning(ProvisionReservation.owner)
                        )
                        if not claimed:
                            raise MappingConflictError("Provisioning reservation expired")

                    # Never overwrite credentials of an instance owned by someone else.
                    owner = await session.scalar(
                        select(UserInstance.user_id).where(UserInstance.instance_uuid == instance_uuid)
                    )
                    if owner is not None and owner != app_user_id:
                        raise MappingConflictError(f"instance {instance_uuid} is already bound to another user")

                    # 1. Instance
                    await session.execute(
                        dialect_insert(session, Instance.__table__)
                        .values(instance_uuid=instance_uuid, **instance_cols)
                        .on_conflict_do_update(index_elements=["instance_uuid"], set_=instance_cols)
                    )

                    # 2. AppUser (an existing user keeps its external_user_id and deliberate role)
                    await session.execute(
                        dialect_insert(session, AppUser.__table__)
                        .values(id=app_user_id, external_user_id=ext_user_id, role=role)
                        .on_conflict_do_nothing(index_elements=["id"])
                    )
                    if role is not None:
                        await session.execute(
                            update(AppUser).where(AppUser.id == app_user_id, AppUser.role.is_(None)).values(role=role)
                        )

                    # 3. UserIdentity
                    await session.execute(
                        dialect_insert(session, UserIdentity.__table__)
                        .values(user_id=app_user_id, provider=provider, provider_user_id=provider_user_id)
                        .on_conflict_do_nothing(index_elements=["provider", "provider_user_id"])
                    )
                    identity_owner = await session.scalar(
                        select(UserIdentity.user_id).where(
                            UserIdentity.provider == provider,
                            UserIdentity.provider_user_id == provider_user_id,
                        )
                    )
                    if identity_owner != app_user_id:
                        raise MappingConflictError(f"identity {provider}:{provider_user_id} belongs to another user")

                    # 4. UserInstance — reassign by DELETE + INSERT (the instance is the PK)
                    await session.execute(
                        delete(UserInstance).where(
                            UserInstance.user_id == app_user_id,
                            UserInstance.instance_uuid != instance_uuid,
                        )
                    )
                    await session.execute(
                        dialect_insert(session, UserInstance.__table__)
                        .values(instance_uuid=instance_uuid, user_id=app_user_id)
                        .on_conflict_do_nothing(index_elements=["instance_uuid"])
                    )
                    final_owner = await session.scalar(
                        select(UserInstance.user_id).where(UserInstance.instance_uuid == instance_uuid)
                    )
                    if final_owner != app_user_id:
                        raise MappingConflictError(f"instance {instance_uuid} is already bound to another user")

                    # 5. Bump the global cache version (same transaction)
                    await self._bump_version(session)
            except IntegrityError as e:
                raise MappingConflictError(f"binding {app_user_id} conflicts with an existing mapping") from e

        # Our own cached entries are now stale by definition; other replicas
        # detect the version mismatch within MAPPING_VERSION_TTL_SEC.
        self._version_state = None
        self.invalidate_cache()
        logger.info(
            "user_instance_bound_successfully",
            provider=provider,
            provider_user_id=provider_user_id,
            instance_uuid=instance_uuid,
        )
        return InstanceInfo(instance_url=instance_url, credentials=credentials, instance_uuid=instance_uuid)
