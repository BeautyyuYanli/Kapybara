"""Typed async repository and domain errors for Kapy's 6-table database."""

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
    MESSAGE_ID_PREFIX,
    PROVIDER_ID_PREFIX,
    ROOM_ID_PREFIX,
    KapyAgent,
    KapyMachineProfile,
    KapyProvider,
    KapyRoom,
    KapyRoomMember,
    KapyRoomMessage,
    generate_prefixed_id,
    utc_now,
)
from .secrets import SecretManager


class StorageError(Exception):
    """Base error raised by Kapy's storage repository."""


class NotFoundError(StorageError):
    """Raised when a requested Kapy entity does not exist."""


class ConflictError(StorageError):
    """Raised on uniqueness violations or blocked referential deletes."""


class ProviderPatch(TypedDict, total=False):
    name: str
    kind: str
    base_url: str | None
    api_key_ref: str | None
    extra_headers_json: Mapping[str, str]


class MachineProfilePatch(TypedDict, total=False):
    name: str
    backend: str
    ownership_mode: str
    opensol_config_json: Mapping[str, Any]
    default_sandbox_spec_json: Mapping[str, Any]
    opensol_connection_config_json: Mapping[str, Any] | None
    opensol_process_manager_config_json: Mapping[str, Any] | None
    idle_stop_ttl_seconds: int
    max_keep_awake_seconds: int


class AgentPatch(TypedDict, total=False):
    name: str
    provider_id: str
    model: str
    machine_profile_id: str | None
    system_prompt: str
    tool_policies_json: Mapping[str, Any]
    mcp_servers_json: Sequence[Mapping[str, Any]]
    status: str


class RoomPatch(TypedDict, total=False):
    title: str
    status: str
    dispatch_policy: str
    default_member_id: str | None
    max_hops: int
    auto_wake_paused: bool


class KapyRepository:
    """Async CRUD repository over Kapy's 6 SQLModel tables."""

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        secret_manager: SecretManager,
    ) -> None:
        self._session_maker = session_maker
        self._secret_manager = secret_manager

    async def ping(self) -> None:
        async with self._session_maker() as session:
            await session.execute(text("SELECT 1"))

    # ------------------------------------------------------------------
    # Providers
    # ------------------------------------------------------------------

    async def list_providers(self) -> list[KapyProvider]:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyProvider).order_by(col(KapyProvider.updated_at).desc())
            )
            return list(res.scalars().all())

    async def get_provider(self, provider_id: str) -> KapyProvider | None:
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
        protected = self._secret_manager.protect(api_key_ref)
        provider = KapyProvider(
            id=provider_id or generate_prefixed_id(PROVIDER_ID_PREFIX),
            name=name.strip(),
            kind=kind.strip(),
            base_url=base_url.strip() if base_url else None,
            api_key_ref=protected,
            extra_headers_json=dict(extra_headers_json or {}),
            updated_at=utc_now(),
        )
        async with self._session_maker() as session:
            session.add(provider)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Provider '{provider.name}' already exists") from exc
            return provider

    async def update_provider(
        self, provider_id: str, **patch: Unpack[ProviderPatch]
    ) -> KapyProvider:
        async with self._session_maker() as session:
            provider = await session.get(KapyProvider, provider_id)
            if provider is None:
                raise NotFoundError(f"Provider '{provider_id}' not found")
            if "name" in patch:
                provider.name = patch["name"].strip()
            if "kind" in patch:
                provider.kind = patch["kind"].strip()
            if "base_url" in patch:
                raw_url = patch["base_url"]
                provider.base_url = raw_url.strip() if raw_url else None
            if "api_key_ref" in patch:
                provider.api_key_ref = self._secret_manager.protect(patch["api_key_ref"])
            if "extra_headers_json" in patch:
                provider.extra_headers_json = dict(patch["extra_headers_json"])
            provider.updated_at = utc_now()
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Provider '{provider.name}' already exists") from exc
            return provider

    async def delete_provider(self, provider_id: str) -> None:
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
                    f"Provider '{provider_id}' is still referenced by an agent"
                ) from exc

    # ------------------------------------------------------------------
    # Machine Profiles (Tier-1 OpenSOL)
    # ------------------------------------------------------------------

    async def list_machine_profiles(self) -> list[KapyMachineProfile]:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyMachineProfile).order_by(col(KapyMachineProfile.updated_at).desc())
            )
            return list(res.scalars().all())

    async def get_machine_profile(self, profile_id: str) -> KapyMachineProfile | None:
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
        idle_stop_ttl_seconds: int = 900,
        max_keep_awake_seconds: int = 3600,
        profile_id: str | None = None,
    ) -> KapyMachineProfile:
        profile = KapyMachineProfile(
            id=profile_id or generate_prefixed_id(MACHINE_PROFILE_ID_PREFIX),
            name=name.strip(),
            backend=backend.strip(),
            ownership_mode=ownership_mode.strip(),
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
                raise ConflictError(f"Machine profile '{profile.name}' already exists") from exc
            return profile

    async def update_machine_profile(
        self, profile_id: str, **patch: Unpack[MachineProfilePatch]
    ) -> KapyMachineProfile:
        async with self._session_maker() as session:
            profile = await session.get(KapyMachineProfile, profile_id)
            if profile is None:
                raise NotFoundError(f"Machine profile '{profile_id}' not found")
            if "name" in patch:
                profile.name = patch["name"].strip()
            if "backend" in patch:
                profile.backend = patch["backend"].strip()
            if "ownership_mode" in patch:
                profile.ownership_mode = patch["ownership_mode"].strip()
            if "opensol_config_json" in patch:
                profile.opensol_config_json = dict(patch["opensol_config_json"])
            if "default_sandbox_spec_json" in patch:
                profile.default_sandbox_spec_json = dict(patch["default_sandbox_spec_json"])
            if "opensol_connection_config_json" in patch:
                val = patch["opensol_connection_config_json"]
                profile.opensol_connection_config_json = dict(val) if val is not None else None
            if "opensol_process_manager_config_json" in patch:
                val = patch["opensol_process_manager_config_json"]
                profile.opensol_process_manager_config_json = (
                    dict(val) if val is not None else None
                )
            if "idle_stop_ttl_seconds" in patch:
                profile.idle_stop_ttl_seconds = patch["idle_stop_ttl_seconds"]
            if "max_keep_awake_seconds" in patch:
                profile.max_keep_awake_seconds = patch["max_keep_awake_seconds"]
            profile.updated_at = utc_now()
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Machine profile '{profile.name}' already exists") from exc
            return profile

    async def delete_machine_profile(self, profile_id: str) -> None:
        async with self._session_maker() as session:
            profile = await session.get(KapyMachineProfile, profile_id)
            if profile is None:
                raise NotFoundError(f"Machine profile '{profile_id}' not found")
            affected = (
                await session.execute(
                    select(KapyAgent).where(col(KapyAgent.machine_profile_id) == profile_id)
                )
            ).scalars().all()
            now = utc_now()
            for agent in affected:
                agent.machine_profile_id = None
                agent.recompute_snapshot_hash()
                agent.updated_at = now
            await session.delete(profile)
            await session.commit()

    # ------------------------------------------------------------------
    # Agents
    # ------------------------------------------------------------------

    async def list_agents(self) -> list[KapyAgent]:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyAgent).order_by(col(KapyAgent.updated_at).desc())
            )
            return list(res.scalars().all())

    async def get_agent(self, agent_id: str) -> KapyAgent | None:
        async with self._session_maker() as session:
            return await session.get(KapyAgent, agent_id)

    async def get_agent_bundle(
        self, agent_id: str
    ) -> tuple[KapyAgent, KapyProvider | None, KapyMachineProfile | None] | None:
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                return None
            provider = await session.get(KapyProvider, agent.provider_id)
            profile = (
                await session.get(KapyMachineProfile, agent.machine_profile_id)
                if agent.machine_profile_id is not None
                else None
            )
            return (agent, provider, profile)

    async def create_agent(
        self,
        *,
        name: str,
        provider_id: str,
        model: str,
        machine_profile_id: str | None = None,
        system_prompt: str = "",
        tool_policies_json: Mapping[str, Any] | None = None,
        mcp_servers_json: Sequence[Mapping[str, Any]] | None = None,
        status: str = "active",
        agent_id: str | None = None,
    ) -> KapyAgent:
        async with self._session_maker() as session:
            if await session.get(KapyProvider, provider_id) is None:
                raise NotFoundError(f"Provider '{provider_id}' not found")
            if machine_profile_id is not None:
                if await session.get(KapyMachineProfile, machine_profile_id) is None:
                    raise NotFoundError(f"Machine profile '{machine_profile_id}' not found")
            agent = KapyAgent(
                id=agent_id or generate_prefixed_id(AGENT_ID_PREFIX),
                name=name.strip(),
                provider_id=provider_id,
                model=model.strip(),
                machine_profile_id=machine_profile_id,
                system_prompt=system_prompt,
                tool_policies_json=dict(tool_policies_json or {}),
                mcp_servers_json=[dict(s) for s in (mcp_servers_json or ())],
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
                raise ConflictError(f"Agent '{agent.name}' already exists") from exc
            return agent

    async def update_agent(self, agent_id: str, **patch: Unpack[AgentPatch]) -> KapyAgent:
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                raise NotFoundError(f"Agent '{agent_id}' not found")
            if "provider_id" in patch:
                if await session.get(KapyProvider, patch["provider_id"]) is None:
                    raise NotFoundError(f"Provider '{patch['provider_id']}' not found")
                agent.provider_id = patch["provider_id"]
            if "machine_profile_id" in patch:
                mp_id = patch["machine_profile_id"]
                if mp_id is not None and await session.get(KapyMachineProfile, mp_id) is None:
                    raise NotFoundError(f"Machine profile '{mp_id}' not found")
                agent.machine_profile_id = mp_id
            if "name" in patch:
                agent.name = patch["name"].strip()
            if "model" in patch:
                agent.model = patch["model"].strip()
            if "system_prompt" in patch:
                agent.system_prompt = patch["system_prompt"]
            if "tool_policies_json" in patch:
                agent.tool_policies_json = dict(patch["tool_policies_json"])
            if "mcp_servers_json" in patch:
                agent.mcp_servers_json = [dict(s) for s in patch["mcp_servers_json"]]
            if "status" in patch:
                agent.status = patch["status"]
            agent.recompute_snapshot_hash()
            agent.updated_at = utc_now()
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(f"Agent '{agent.name}' already exists") from exc
            return agent

    async def delete_agent(self, agent_id: str) -> None:
        async with self._session_maker() as session:
            agent = await session.get(KapyAgent, agent_id)
            if agent is None:
                raise NotFoundError(f"Agent '{agent_id}' not found")
            await session.delete(agent)
            await session.commit()

    # ------------------------------------------------------------------
    # Rooms, Members & Authoritative Room Messages (Host-owned, D10)
    # ------------------------------------------------------------------

    async def list_rooms(self) -> list[KapyRoom]:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyRoom).order_by(col(KapyRoom.updated_at).desc())
            )
            return list(res.scalars().all())

    async def get_room(self, room_id: str) -> KapyRoom | None:
        async with self._session_maker() as session:
            return await session.get(KapyRoom, room_id)

    async def create_room(
        self,
        *,
        resource_group_id: str,
        title: str = "Untitled Room",
        dispatch_policy: str = "targeted",
        max_hops: int = 4,
        room_id: str | None = None,
    ) -> KapyRoom:
        now = utc_now()
        room = KapyRoom(
            room_id=room_id or generate_prefixed_id(ROOM_ID_PREFIX),
            title=title.strip() or "Untitled Room",
            resource_group_id=resource_group_id,
            status="active",
            dispatch_policy=dispatch_policy,
            max_hops=max(0, max_hops),
            auto_wake_paused=False,
            last_seq=0,
            created_at=now,
            updated_at=now,
        )
        async with self._session_maker() as session:
            session.add(room)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Room for ResourceGroup '{resource_group_id}' already exists"
                ) from exc
            return room

    async def update_room(self, room_id: str, **patch: Unpack[RoomPatch]) -> KapyRoom:
        async with self._session_maker() as session:
            room = await session.get(KapyRoom, room_id)
            if room is None:
                raise NotFoundError(f"Room '{room_id}' not found")
            if "title" in patch:
                room.title = patch["title"].strip() or room.title
            if "status" in patch:
                room.status = patch["status"]
            if "dispatch_policy" in patch:
                room.dispatch_policy = patch["dispatch_policy"]
            if "default_member_id" in patch:
                room.default_member_id = patch["default_member_id"]
            if "max_hops" in patch:
                room.max_hops = max(0, patch["max_hops"])
            if "auto_wake_paused" in patch:
                room.auto_wake_paused = patch["auto_wake_paused"]
            room.updated_at = utc_now()
            await session.commit()
            return room

    async def delete_room(self, room_id: str) -> bool:
        async with self._session_maker() as session:
            res: CursorResult[Any] = await session.execute(  # type: ignore[assignment]
                delete(KapyRoom).where(col(KapyRoom.room_id) == room_id)
            )
            await session.commit()
            return bool(res.rowcount and res.rowcount > 0)

    async def list_room_members(self, room_id: str) -> list[KapyRoomMember]:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyRoomMember)
                .where(col(KapyRoomMember.room_id) == room_id)
                .order_by(col(KapyRoomMember.created_at).asc())
            )
            return list(res.scalars().all())

    async def get_room_member(self, room_id: str, member_id: str) -> KapyRoomMember | None:
        async with self._session_maker() as session:
            return await session.get(KapyRoomMember, (room_id, member_id))

    async def find_member_by_thread(
        self, room_id: str, thread_id: str
    ) -> KapyRoomMember | None:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyRoomMember).where(
                    col(KapyRoomMember.room_id) == room_id,
                    col(KapyRoomMember.thread_id) == thread_id,
                )
            )
            return res.scalars().first()

    async def upsert_room_member(
        self,
        *,
        room_id: str,
        member_id: str,
        member_kind: str,
        display_name: str,
        agent_id: str | None = None,
        thread_id: str | None = None,
        auto_wake: bool = True,
    ) -> KapyRoomMember:
        async with self._session_maker() as session:
            room = await session.get(KapyRoom, room_id)
            if room is None:
                raise NotFoundError(f"Room '{room_id}' not found")
            existing = await session.get(KapyRoomMember, (room_id, member_id))
            if existing is not None:
                existing.display_name = display_name.strip() or existing.display_name
                existing.auto_wake = auto_wake
                if thread_id is not None:
                    existing.thread_id = thread_id
                if agent_id is not None:
                    existing.agent_id = agent_id
                room.updated_at = utc_now()
                await session.commit()
                return existing

            member = KapyRoomMember(
                room_id=room_id,
                member_id=member_id,
                member_kind=member_kind,
                agent_id=agent_id,
                thread_id=thread_id,
                display_name=display_name.strip() or member_id,
                auto_wake=auto_wake,
                created_at=utc_now(),
            )
            session.add(member)
            room.updated_at = utc_now()
            await session.commit()
            return member

    async def remove_room_member(self, room_id: str, member_id: str) -> KapyRoomMember | None:
        async with self._session_maker() as session:
            member = await session.get(KapyRoomMember, (room_id, member_id))
            if member is None:
                return None
            await session.delete(member)
            room = await session.get(KapyRoom, room_id)
            if room is not None:
                if room.default_member_id == member_id:
                    room.default_member_id = None
                room.updated_at = utc_now()
            await session.commit()
            return member

    async def list_room_messages(
        self,
        room_id: str,
        *,
        after_seq: int = 0,
        limit: int = 100,
        search: str | None = None,
    ) -> list[KapyRoomMessage]:
        async with self._session_maker() as session:
            stmt = select(KapyRoomMessage).where(
                col(KapyRoomMessage.room_id) == room_id,
                col(KapyRoomMessage.seq) > after_seq,
            )
            if search and search.strip():
                stmt = stmt.where(col(KapyRoomMessage.body_text).ilike(f"%{search.strip()}%"))
            stmt = stmt.order_by(col(KapyRoomMessage.seq).asc()).limit(limit)
            res = await session.execute(stmt)
            return list(res.scalars().all())

    async def get_latest_room_message(self, room_id: str) -> KapyRoomMessage | None:
        async with self._session_maker() as session:
            res = await session.execute(
                select(KapyRoomMessage)
                .where(col(KapyRoomMessage.room_id) == room_id)
                .order_by(col(KapyRoomMessage.seq).desc())
                .limit(1)
            )
            return res.scalars().first()

    async def create_room_message(
        self,
        *,
        room_id: str,
        sender_kind: str,
        sender_id: str,
        sender_name: str,
        body_text: str,
        target_member_ids: Sequence[str] = (),
        reply_to_message_id: str | None = None,
        hop_count: int = 0,
        attachments: Sequence[Mapping[str, Any]] = (),
        kaly_event_id: str | None = None,
    ) -> tuple[KapyRoomMessage, bool]:
        """Insert a room message with monotonic ``seq``; idempotent on ``kaly_event_id``."""
        async with self._session_maker() as session:
            if kaly_event_id is not None:
                dup = (
                    await session.execute(
                        select(KapyRoomMessage).where(
                            col(KapyRoomMessage.kaly_event_id) == kaly_event_id
                        )
                    )
                ).scalars().first()
                if dup is not None:
                    return (dup, False)

            room_stmt = select(KapyRoom).where(col(KapyRoom.room_id) == room_id)
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                room_stmt = room_stmt.with_for_update()
            room = (await session.execute(room_stmt)).scalars().first()
            if room is None:
                raise NotFoundError(f"Room '{room_id}' not found")

            now = utc_now()
            room.last_seq += 1
            room.updated_at = now
            msg = KapyRoomMessage(
                message_id=generate_prefixed_id(MESSAGE_ID_PREFIX),
                room_id=room_id,
                seq=room.last_seq,
                kaly_event_id=kaly_event_id,
                sender_kind=sender_kind,
                sender_id=sender_id,
                sender_name=sender_name,
                target_member_ids_json=list(target_member_ids),
                reply_to_message_id=reply_to_message_id,
                hop_count=max(0, hop_count),
                body_text=body_text,
                attachments_json=[dict(a) for a in attachments],
                created_at=now,
            )
            session.add(msg)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if kaly_event_id is not None:
                    dup = (
                        await session.execute(
                            select(KapyRoomMessage).where(
                                col(KapyRoomMessage.kaly_event_id) == kaly_event_id
                            )
                        )
                    ).scalars().first()
                    if dup is not None:
                        return (dup, False)
                raise
            return (msg, True)
