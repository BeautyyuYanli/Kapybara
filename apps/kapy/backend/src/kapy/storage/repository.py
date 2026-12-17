"""Typed async repository and domain errors for Kapy's independent database.

Encapsulates all persistence operations for providers, machine profiles,
agents, and thin channel bookmarks while enforcing domain invariants:
- Recomputes ``KapyAgent.active_snapshot_hash`` on every agent create/update and
  whenever a referenced machine profile is deleted.
- Relies on database ``ON DELETE RESTRICT`` to block provider deletion while
  referenced by any agent (translated to ``ConflictError`` -> HTTP ``409``).
- Handles concurrent bookmark upserts safely across sessions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict, Unpack

from sqlalchemy import CursorResult, delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from .models import (
    AGENT_ID_PREFIX,
    MACHINE_PROFILE_ID_PREFIX,
    PROVIDER_ID_PREFIX,
    KapyAgent,
    KapyChannelBookmark,
    KapyMachineProfile,
    KapyProvider,
    generate_prefixed_id,
    utc_now,
)
from .secrets import SecretManager


class StorageError(Exception):
    """Base error raised by Kapy's storage repository."""


class NotFoundError(StorageError):
    """Raised when a requested Kapy configuration entity does not exist."""


class ConflictError(StorageError):
    """Raised on uniqueness violations or blocked referential deletes."""


class ProviderPatch(TypedDict, total=False):
    """Partial update fields for ``KapyRepository.update_provider``."""

    name: str
    kind: str
    base_url: str | None
    api_key_ref: str | None
    extra_headers_json: Mapping[str, str]


class MachineProfilePatch(TypedDict, total=False):
    """Partial update fields for ``KapyRepository.update_machine_profile``."""

    name: str
    backend: str
    ownership_mode: str
    opensol_config_json: Mapping[str, Any]
    default_sandbox_spec_json: Mapping[str, Any]
    opensol_connection_config_json: Mapping[str, Any] | None
    opensol_process_manager_config_json: Mapping[str, Any] | None
    daemon_dial_json: Mapping[str, Any]
    idle_stop_ttl_seconds: int
    max_keep_awake_seconds: int


class AgentPatch(TypedDict, total=False):
    """Partial update fields for ``KapyRepository.update_agent``."""

    name: str
    provider_id: str
    model: str
    harness: str
    machine_profile_id: str | None
    system_prompt: str
    tool_policies_json: Mapping[str, Any]
    mcp_servers_json: Sequence[Mapping[str, Any]]
    status: str


class BookmarkPatch(TypedDict, total=False):
    """Partial update fields for ``KapyRepository.update_bookmark``."""

    title: str
    resource_group_id: str


class KapyRepository:
    """Async CRUD repository over Kapy's four lightweight SQLModel tables.

    Each method opens a short-lived ``AsyncSession`` from ``session_maker``
    (configured with ``expire_on_commit=False``) so handlers never hold database
    connections open across upstream Kaly network calls.
    """

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        secret_manager: SecretManager,
    ) -> None:
        self._session_maker = session_maker
        self._secret_manager = secret_manager

    async def ping(self) -> None:
        """Verify live database connectivity with ``SELECT 1``."""
        async with self._session_maker() as session:
            await session.execute(text("SELECT 1"))

    # ------------------------------------------------------------------
    # Providers
    # ------------------------------------------------------------------

    async def list_providers(self) -> list[KapyProvider]:
        """List all providers ordered by most recently updated first."""
        async with self._session_maker() as session:
            stmt = select(KapyProvider).order_by(
                col(KapyProvider.updated_at).desc(),
                col(KapyProvider.id).asc(),
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_provider(self, provider_id: str) -> KapyProvider | None:
        """Fetch a provider by primary key, or ``None`` if absent."""
        async with self._session_maker() as session:
            return await session.get(KapyProvider, provider_id)

    async def create_provider(
        self,
        *,
        name: str,
        kind: str,
        base_url: str | None = None,
        api_key_ref: str | None = None,
        extra_headers_json: Mapping[str, str] | None = None,
        provider_id: str | None = None,
    ) -> KapyProvider:
        """Create a provider after protecting ``api_key_ref`` via ``SecretManager``.

        Raises ``SecretValidationError`` on invalid/reserved secret references
        and ``ConflictError`` if ``name`` or ``provider_id`` already exists.
        """
        protected_ref = self._secret_manager.protect(api_key_ref)
        provider = KapyProvider(
            id=provider_id or generate_prefixed_id(PROVIDER_ID_PREFIX),
            name=name,
            kind=kind,
            base_url=base_url,
            api_key_ref=protected_ref,
            extra_headers_json=dict(extra_headers_json or {}),
            updated_at=utc_now(),
        )
        async with self._session_maker() as session:
            session.add(provider)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Provider with name '{name}' or id '{provider.id}' already exists"
                ) from exc
            return provider

    async def update_provider(
        self,
        provider_id: str,
        **updates: Unpack[ProviderPatch],
    ) -> KapyProvider:
        """Partially update a provider; omitted keys remain unchanged.

        Passing ``api_key_ref=None`` clears the stored credential, while
        omitting ``api_key_ref`` preserves the existing protected value.
        Raises ``NotFoundError``, ``SecretValidationError``, or ``ConflictError``.
        """
        has_api_key_update = "api_key_ref" in updates
        protected_ref = (
            self._secret_manager.protect(updates["api_key_ref"]) if has_api_key_update else None
        )
        async with self._session_maker() as session:
            provider = await session.get(KapyProvider, provider_id)
            if provider is None:
                raise NotFoundError(f"Provider '{provider_id}' not found")

            if "name" in updates:
                provider.name = updates["name"]
            if "kind" in updates:
                provider.kind = updates["kind"]
            if "base_url" in updates:
                provider.base_url = updates["base_url"]
            if has_api_key_update:
                provider.api_key_ref = protected_ref
            if "extra_headers_json" in updates:
                provider.extra_headers_json = dict(updates["extra_headers_json"])
            provider.updated_at = utc_now()

            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Provider name '{provider.name}' already exists") from exc
            return provider

    async def delete_provider(self, provider_id: str) -> None:
        """Delete a provider by primary key.

        Relies on the database ``ON DELETE RESTRICT`` foreign key on
        ``kapy_agents.provider_id`` to reject deletion while referenced.
        Raises ``NotFoundError`` if absent and ``ConflictError`` if referenced.
        """
        async with self._session_maker() as session:
            provider = await session.get(KapyProvider, provider_id)
            if provider is None:
                raise NotFoundError(f"Provider '{provider_id}' not found")

            await session.delete(provider)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Provider '{provider_id}' is referenced by at least one agent"
                ) from exc

    # ------------------------------------------------------------------
    # Machine Profiles
    # ------------------------------------------------------------------

    async def list_machine_profiles(self) -> list[KapyMachineProfile]:
        """List all machine profiles ordered by most recently updated first."""
        async with self._session_maker() as session:
            stmt = select(KapyMachineProfile).order_by(
                col(KapyMachineProfile.updated_at).desc(),
                col(KapyMachineProfile.id).asc(),
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_machine_profile(self, profile_id: str) -> KapyMachineProfile | None:
        """Fetch a machine profile by primary key, or ``None`` if absent."""
        async with self._session_maker() as session:
            return await session.get(KapyMachineProfile, profile_id)

    async def create_machine_profile(
        self,
        *,
        name: str,
        backend: str,
        ownership_mode: str = "managed",
        opensol_config_json: Mapping[str, Any] | None = None,
        default_sandbox_spec_json: Mapping[str, Any] | None = None,
        opensol_connection_config_json: Mapping[str, Any] | None = None,
        opensol_process_manager_config_json: Mapping[str, Any] | None = None,
        daemon_dial_json: Mapping[str, Any] | None = None,
        idle_stop_ttl_seconds: int = 900,
        max_keep_awake_seconds: int = 3600,
        profile_id: str | None = None,
    ) -> KapyMachineProfile:
        """Create an orthogonal OpenSOL machine profile template; raises ``ConflictError``."""
        dial_dict = dict(daemon_dial_json) if daemon_dial_json is not None else {"mode": "none"}
        dial_dict.setdefault("mode", "none")
        profile = KapyMachineProfile(
            id=profile_id or generate_prefixed_id(MACHINE_PROFILE_ID_PREFIX),
            name=name,
            backend=backend,
            ownership_mode=ownership_mode,
            opensol_config_json=dict(opensol_config_json or {}),
            default_sandbox_spec_json=dict(default_sandbox_spec_json or {}),
            opensol_connection_config_json=(
                dict(opensol_connection_config_json)
                if opensol_connection_config_json is not None
                else None
            ),
            opensol_process_manager_config_json=(
                dict(opensol_process_manager_config_json)
                if opensol_process_manager_config_json is not None
                else None
            ),
            daemon_dial_json=dial_dict,
            idle_stop_ttl_seconds=idle_stop_ttl_seconds,
            max_keep_awake_seconds=max_keep_awake_seconds,
            updated_at=utc_now(),
        )
        async with self._session_maker() as session:
            session.add(profile)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Machine profile with name '{name}' or id '{profile.id}' already exists"
                ) from exc
            return profile

    async def update_machine_profile(
        self,
        profile_id: str,
        **updates: Unpack[MachineProfilePatch],
    ) -> KapyMachineProfile:
        """Partially update a machine profile; raises ``NotFoundError`` or ``ConflictError``."""
        async with self._session_maker() as session:
            profile = await session.get(KapyMachineProfile, profile_id)
            if profile is None:
                raise NotFoundError(f"Machine profile '{profile_id}' not found")

            if "name" in updates:
                profile.name = updates["name"]
            if "backend" in updates:
                profile.backend = updates["backend"]
            if "ownership_mode" in updates:
                profile.ownership_mode = updates["ownership_mode"]
            if "opensol_config_json" in updates:
                profile.opensol_config_json = dict(updates["opensol_config_json"])
            if "default_sandbox_spec_json" in updates:
                profile.default_sandbox_spec_json = dict(updates["default_sandbox_spec_json"])
            if "opensol_connection_config_json" in updates:
                raw_conn = updates["opensol_connection_config_json"]
                profile.opensol_connection_config_json = (
                    dict(raw_conn) if raw_conn is not None else None
                )
            if "opensol_process_manager_config_json" in updates:
                raw_pm = updates["opensol_process_manager_config_json"]
                profile.opensol_process_manager_config_json = (
                    dict(raw_pm) if raw_pm is not None else None
                )
            if "daemon_dial_json" in updates:
                dial_dict = dict(updates["daemon_dial_json"])
                dial_dict.setdefault("mode", "none")
                profile.daemon_dial_json = dial_dict
            if "idle_stop_ttl_seconds" in updates:
                profile.idle_stop_ttl_seconds = updates["idle_stop_ttl_seconds"]
            if "max_keep_awake_seconds" in updates:
                profile.max_keep_awake_seconds = updates["max_keep_awake_seconds"]
            profile.updated_at = utc_now()

            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Machine profile name '{profile.name}' already exists"
                ) from exc
            return profile

    async def delete_machine_profile(self, profile_id: str) -> None:
        """Delete a machine profile and refresh ``active_snapshot_hash`` on referencing agents.

        Database foreign keys enforce ``ON DELETE SET NULL``; updating affected
        agents explicitly in the same transaction keeps their deterministic
        ``active_snapshot_hash`` in sync with the cleared ``machine_profile_id``.
        Raises ``NotFoundError`` if the profile does not exist.
        """
        async with self._session_maker() as session:
            profile = await session.get(KapyMachineProfile, profile_id)
            if profile is None:
                raise NotFoundError(f"Machine profile '{profile_id}' not found")

            agents_stmt = select(KapyAgent).where(
                col(KapyAgent.machine_profile_id) == profile_id
            )
            referencing_agents = list((await session.execute(agents_stmt)).scalars().all())
            now = utc_now()
            for agent in referencing_agents:
                agent.machine_profile_id = None
                agent.recompute_snapshot_hash()
                agent.updated_at = now

            await session.flush()
            await session.delete(profile)
            await session.commit()

    # ------------------------------------------------------------------
    # Agents
    # ------------------------------------------------------------------

    async def list_agents(self, *, status: str | None = None) -> list[KapyAgent]:
        """List agents, optionally filtered by ``status`` (``active`` or ``archived``)."""
        async with self._session_maker() as session:
            stmt = select(KapyAgent)
            if status is not None:
                stmt = stmt.where(col(KapyAgent.status) == status)
            stmt = stmt.order_by(
                col(KapyAgent.updated_at).desc(),
                col(KapyAgent.id).asc(),
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_agent(self, agent_id: str) -> KapyAgent | None:
        """Fetch an agent by primary key, or ``None`` if absent."""
        async with self._session_maker() as session:
            return await session.get(KapyAgent, agent_id)

    async def get_agent_bundle(
        self, agent_id: str
    ) -> tuple[KapyAgent, KapyProvider | None, KapyMachineProfile | None] | None:
        """Fetch an agent with its linked provider and optional machine profile in one session."""
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                return None
            provider = await session.get(KapyProvider, agent.provider_id)
            machine_profile = (
                await session.get(KapyMachineProfile, agent.machine_profile_id)
                if agent.machine_profile_id is not None
                else None
            )
            return (agent, provider, machine_profile)

    async def create_agent(
        self,
        *,
        name: str,
        provider_id: str,
        model: str,
        harness: str = "pydantic_ai",
        machine_profile_id: str | None = None,
        system_prompt: str = "",
        tool_policies_json: Mapping[str, Any] | None = None,
        mcp_servers_json: Sequence[Mapping[str, Any]] | None = None,
        status: str = "active",
        agent_id: str | None = None,
    ) -> KapyAgent:
        """Create an agent preset and compute its initial ``active_snapshot_hash``.

        Raises ``NotFoundError`` if ``provider_id`` or ``machine_profile_id``
        does not exist, and ``ConflictError`` on duplicate ``name`` or ``id``.
        """
        async with self._session_maker() as session:
            if await session.get(KapyProvider, provider_id) is None:
                raise NotFoundError(f"Provider '{provider_id}' not found")
            if (
                machine_profile_id is not None
                and await session.get(KapyMachineProfile, machine_profile_id) is None
            ):
                raise NotFoundError(f"Machine profile '{machine_profile_id}' not found")

            agent = KapyAgent(
                id=agent_id or generate_prefixed_id(AGENT_ID_PREFIX),
                name=name,
                provider_id=provider_id,
                model=model,
                harness=harness,
                machine_profile_id=machine_profile_id,
                system_prompt=system_prompt,
                tool_policies_json=dict(tool_policies_json or {}),
                mcp_servers_json=[dict(server) for server in (mcp_servers_json or [])],
                active_snapshot_hash="",
                status=status,
                updated_at=utc_now(),
            )
            agent.recompute_snapshot_hash()
            session.add(agent)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Agent with name '{name}' or id '{agent.id}' already exists"
                ) from exc
            return agent

    async def update_agent(
        self,
        agent_id: str,
        **updates: Unpack[AgentPatch],
    ) -> KapyAgent:
        """Partially update an agent and recompute ``active_snapshot_hash``.

        Passing ``machine_profile_id=None`` explicitly unbinds the profile.
        Raises ``NotFoundError`` or ``ConflictError``.
        """
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                raise NotFoundError(f"Agent '{agent_id}' not found")

            if "provider_id" in updates:
                new_provider_id = updates["provider_id"]
                if await session.get(KapyProvider, new_provider_id) is None:
                    raise NotFoundError(f"Provider '{new_provider_id}' not found")
                agent.provider_id = new_provider_id

            if "machine_profile_id" in updates:
                new_profile_id = updates["machine_profile_id"]
                if (
                    new_profile_id is not None
                    and await session.get(KapyMachineProfile, new_profile_id) is None
                ):
                    raise NotFoundError(f"Machine profile '{new_profile_id}' not found")
                agent.machine_profile_id = new_profile_id

            if "name" in updates:
                agent.name = updates["name"]
            if "model" in updates:
                agent.model = updates["model"]
            if "harness" in updates:
                agent.harness = updates["harness"]
            if "system_prompt" in updates:
                agent.system_prompt = updates["system_prompt"]
            if "tool_policies_json" in updates:
                agent.tool_policies_json = dict(updates["tool_policies_json"])
            if "mcp_servers_json" in updates:
                agent.mcp_servers_json = [dict(server) for server in updates["mcp_servers_json"]]
            if "status" in updates:
                agent.status = updates["status"]

            agent.recompute_snapshot_hash()
            agent.updated_at = utc_now()

            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Agent name '{agent.name}' already exists") from exc
            return agent

    async def delete_agent(self, agent_id: str) -> None:
        """Delete an agent preset by primary key; raises ``NotFoundError`` if absent."""
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                raise NotFoundError(f"Agent '{agent_id}' not found")
            await session.delete(agent)
            await session.commit()

    # ------------------------------------------------------------------
    # Thin Channel Bookmarks
    # ------------------------------------------------------------------

    async def list_bookmarks(
        self, *, resource_group_id: str | None = None
    ) -> list[KapyChannelBookmark]:
        """List thin sidebar channel bookmarks, optionally filtered by group."""
        async with self._session_maker() as session:
            stmt = select(KapyChannelBookmark)
            if resource_group_id is not None:
                stmt = stmt.where(
                    col(KapyChannelBookmark.resource_group_id) == resource_group_id
                )
            stmt = stmt.order_by(
                col(KapyChannelBookmark.updated_at).desc(),
                col(KapyChannelBookmark.channel_id).asc(),
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_bookmark(self, channel_id: str) -> KapyChannelBookmark | None:
        """Fetch a channel bookmark by ``channel_id``."""
        async with self._session_maker() as session:
            return await session.get(KapyChannelBookmark, channel_id)

    async def create_bookmark(
        self,
        *,
        channel_id: str,
        resource_group_id: str,
        title: str = "",
    ) -> KapyChannelBookmark:
        """Insert a new channel bookmark, failing with ``ConflictError`` if duplicate."""
        now = utc_now()
        bookmark = KapyChannelBookmark(
            channel_id=channel_id,
            resource_group_id=resource_group_id,
            title=title,
            created_at=now,
            updated_at=now,
        )
        async with self._session_maker() as session:
            session.add(bookmark)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Bookmark for channel '{channel_id}' already exists") from exc
            return bookmark

    async def upsert_bookmark(
        self,
        *,
        channel_id: str,
        resource_group_id: str,
        title: str = "",
        preserve_existing_title: bool = False,
    ) -> KapyChannelBookmark:
        """Idempotently create or update a thin sidebar bookmark.

        Safe under concurrent calls for the same ``channel_id``: if a racing
        insert hits ``IntegrityError``, rolls back, re-fetches the winning row,
        and applies the update while respecting ``preserve_existing_title``.
        """
        now = utc_now()
        async with self._session_maker() as session:
            existing = await session.get(KapyChannelBookmark, channel_id)
            if existing is None:
                bookmark = KapyChannelBookmark(
                    channel_id=channel_id,
                    resource_group_id=resource_group_id,
                    title=title,
                    created_at=now,
                    updated_at=now,
                )
                session.add(bookmark)
                try:
                    await session.commit()
                    return bookmark
                except IntegrityError:
                    await session.rollback()
                    existing = await session.get(KapyChannelBookmark, channel_id)
                    if existing is None:
                        raise

            existing.resource_group_id = resource_group_id
            if not preserve_existing_title:
                existing.title = title
            existing.updated_at = utc_now()
            await session.commit()
            return existing

    async def update_bookmark(
        self,
        channel_id: str,
        **updates: Unpack[BookmarkPatch],
    ) -> KapyChannelBookmark:
        """Update a channel bookmark's title or resource group; raises ``NotFoundError``."""
        async with self._session_maker() as session:
            bookmark = await session.get(KapyChannelBookmark, channel_id)
            if bookmark is None:
                raise NotFoundError(f"Bookmark '{channel_id}' not found")
            if "title" in updates:
                bookmark.title = updates["title"]
            if "resource_group_id" in updates:
                bookmark.resource_group_id = updates["resource_group_id"]
            bookmark.updated_at = utc_now()
            await session.commit()
            return bookmark

    async def delete_bookmark(self, channel_id: str) -> None:
        """Delete a single channel bookmark; raises ``NotFoundError`` if absent."""
        async with self._session_maker() as session:
            bookmark = await session.get(KapyChannelBookmark, channel_id)
            if bookmark is None:
                raise NotFoundError(f"Bookmark '{channel_id}' not found")
            await session.delete(bookmark)
            await session.commit()

    async def delete_bookmarks_by_resource_group(self, resource_group_id: str) -> int:
        """Delete all local channel bookmarks belonging to a tombstoned ResourceGroup."""
        async with self._session_maker() as session:
            stmt = delete(KapyChannelBookmark).where(
                col(KapyChannelBookmark.resource_group_id) == resource_group_id
            )
            result = await session.execute(stmt)
            await session.commit()
            if isinstance(result, CursorResult) and result.rowcount is not None:
                return result.rowcount
            return 0
