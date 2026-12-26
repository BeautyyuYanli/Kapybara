"""SQLModel table definitions and deterministic agent snapshot hashing for Kapy.

Kapy's independent database (``kapy`` logical DB on shared PostgreSQL 17 or
local SQLite) stores 6 Kapy-owned product tables (Design 01 §3 / D10):
1. ``kapy_providers``
2. ``kapy_machine_profiles`` (pure Tier-1 OpenSOL templates, zero ``daemon_dial``)
3. ``kapy_agents`` (opaque ``profile_id`` for Kaly Threads, zero ``harness``)
4. ``kapy_rooms`` (host-owned Rooms with routing & anti-loop guardrails)
5. ``kapy_room_members`` (human users & Kaly Agent Threads in a Room)
6. ``kapy_room_messages`` (authoritative chat history with idempotent ``kaly_event_id``)
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlmodel import Field, SQLModel

PROVIDER_ID_PREFIX = "prov"
MACHINE_PROFILE_ID_PREFIX = "mp"
AGENT_ID_PREFIX = "agt"
ROOM_ID_PREFIX = "rm"
MESSAGE_ID_PREFIX = "msg"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def generate_prefixed_id(prefix: str) -> str:
    """Generate a compact random identifier of the form ``<prefix>_<16-hex>``."""
    return f"{prefix}_{secrets.token_hex(8)}"


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """SQLAlchemy type ensuring timezone-aware UTC datetimes on PG and SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        del dialect
        return _ensure_utc(value)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        del dialect
        return _ensure_utc(value)


def compute_agent_snapshot_hash(
    *,
    provider_id: str,
    model: str,
    machine_profile_id: str | None,
    system_prompt: str,
    tool_policies_json: Mapping[str, Any],
    mcp_servers_json: Sequence[Mapping[str, Any]],
) -> str:
    """Compute the deterministic ``sha256:<digest>`` for an agent's execution config."""
    payload = {
        "provider_id": provider_id,
        "model": model,
        "machine_profile_id": machine_profile_id,
        "system_prompt": system_prompt,
        "tool_policies": tool_policies_json,
        "mcp_servers": list(mcp_servers_json),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class KapyProvider(SQLModel, table=True):
    """LLM provider configuration owned by Kapy."""

    __tablename__ = "kapy_providers"

    id: str = Field(
        default_factory=lambda: generate_prefixed_id(PROVIDER_ID_PREFIX),
        sa_column=Column(String(128), primary_key=True),
    )
    name: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True, index=True),
    )
    kind: str = Field(sa_column=Column(String(64), nullable=False))
    base_url: str | None = Field(default=None, sa_column=Column(String(2048), nullable=True))
    api_key_ref: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    extra_headers_json: dict[str, str] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False, server_default=text("'{}'")),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )


class KapyMachineProfile(SQLModel, table=True):
    """Pure Tier-1 OpenSOL machine backend profile template owned by Kapy."""

    __tablename__ = "kapy_machine_profiles"

    id: str = Field(
        default_factory=lambda: generate_prefixed_id(MACHINE_PROFILE_ID_PREFIX),
        sa_column=Column(String(128), primary_key=True),
    )
    name: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True, index=True),
    )
    backend: str = Field(sa_column=Column(String(64), nullable=False))
    ownership_mode: str = Field(
        default="managed",
        sa_column=Column(String(32), nullable=False, server_default=text("'managed'")),
    )
    opensol_config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False, server_default=text("'{}'")),
    )
    default_sandbox_spec_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False, server_default=text("'{}'")),
    )
    opensol_connection_config_json: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    opensol_process_manager_config_json: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    idle_stop_ttl_seconds: int = Field(
        default=900,
        sa_column=Column(Integer, nullable=False, server_default=text("900")),
    )
    max_keep_awake_seconds: int = Field(
        default=3600,
        sa_column=Column(Integer, nullable=False, server_default=text("3600")),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )


class KapyAgent(SQLModel, table=True):
    """Agent preset owned by Kapy and passed to Kaly Threads as opaque ``profile_id``."""

    __tablename__ = "kapy_agents"

    id: str = Field(
        default_factory=lambda: generate_prefixed_id(AGENT_ID_PREFIX),
        sa_column=Column(String(128), primary_key=True),
    )
    name: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True, index=True),
    )
    provider_id: str = Field(
        sa_column=Column(
            String(128),
            ForeignKey(
                "kapy_providers.id",
                name="fk_kapy_agents_provider_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
            index=True,
        ),
    )
    model: str = Field(sa_column=Column(String(255), nullable=False))
    machine_profile_id: str | None = Field(
        default=None,
        sa_column=Column(
            String(128),
            ForeignKey(
                "kapy_machine_profiles.id",
                name="fk_kapy_agents_machine_profile_id",
                ondelete="SET NULL",
            ),
            nullable=True,
            index=True,
        ),
    )
    system_prompt: str = Field(
        default="",
        sa_column=Column(Text, nullable=False, server_default=text("''")),
    )
    tool_policies_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False, server_default=text("'{}'")),
    )
    mcp_servers_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    active_snapshot_hash: str = Field(sa_column=Column(String(80), nullable=False))
    status: str = Field(
        default="active",
        sa_column=Column(String(32), nullable=False, server_default=text("'active'")),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )

    def recompute_snapshot_hash(self) -> str:
        self.active_snapshot_hash = compute_agent_snapshot_hash(
            provider_id=self.provider_id,
            model=self.model,
            machine_profile_id=self.machine_profile_id,
            system_prompt=self.system_prompt,
            tool_policies_json=self.tool_policies_json,
            mcp_servers_json=self.mcp_servers_json,
        )
        return self.active_snapshot_hash


class KapyRoom(SQLModel, table=True):
    """Host-owned 1:1 or multi-agent collaboration room mapped 1:1 to a Kaly ResourceGroup."""

    __tablename__ = "kapy_rooms"

    room_id: str = Field(
        default_factory=lambda: generate_prefixed_id(ROOM_ID_PREFIX),
        sa_column=Column(String(128), primary_key=True),
    )
    title: str = Field(
        default="Untitled Room",
        sa_column=Column(String(255), nullable=False, server_default=text("'Untitled Room'")),
    )
    resource_group_id: str = Field(
        sa_column=Column(String(128), nullable=False, unique=True, index=True),
    )
    status: str = Field(
        default="active",
        sa_column=Column(String(32), nullable=False, server_default=text("'active'")),
    )
    dispatch_policy: str = Field(
        default="targeted",
        sa_column=Column(String(32), nullable=False, server_default=text("'targeted'")),
    )
    default_member_id: str | None = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )
    max_hops: int = Field(
        default=4,
        sa_column=Column(Integer, nullable=False, server_default=text("4")),
    )
    auto_wake_paused: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    last_seq: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )


class KapyRoomMember(SQLModel, table=True):
    """Human or Kaly Agent Thread participating in a ``KapyRoom``."""

    __tablename__ = "kapy_room_members"
    __table_args__ = (Index("ix_kapy_room_members_thread_id", "thread_id"),)

    room_id: str = Field(
        sa_column=Column(
            String(128),
            ForeignKey("kapy_rooms.room_id", name="fk_kapy_rm_room_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
    )
    member_id: str = Field(
        sa_column=Column(String(128), primary_key=True, nullable=False),
    )
    member_kind: str = Field(
        sa_column=Column(String(32), nullable=False),
    )
    agent_id: str | None = Field(
        default=None,
        sa_column=Column(
            String(128),
            ForeignKey("kapy_agents.id", name="fk_kapy_rm_agent_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    thread_id: str | None = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )
    display_name: str = Field(
        sa_column=Column(String(255), nullable=False),
    )
    auto_wake: bool = Field(
        default=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("true")),
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )


class KapyRoomMessage(SQLModel, table=True):
    """Authoritative host-owned chat message table with idempotent ``kaly_event_id``."""

    __tablename__ = "kapy_room_messages"
    __table_args__ = (
        UniqueConstraint("room_id", "seq", name="uq_kapy_room_messages_room_seq"),
        UniqueConstraint("kaly_event_id", name="uq_kapy_room_messages_kaly_event_id"),
        Index("ix_kapy_room_messages_room_created", "room_id", "created_at"),
    )

    message_id: str = Field(
        default_factory=lambda: generate_prefixed_id(MESSAGE_ID_PREFIX),
        sa_column=Column(String(128), primary_key=True),
    )
    room_id: str = Field(
        sa_column=Column(
            String(128),
            ForeignKey("kapy_rooms.room_id", name="fk_kapy_rmsg_room_id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    seq: int = Field(sa_column=Column(Integer, nullable=False))
    kaly_event_id: str | None = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )
    sender_kind: str = Field(sa_column=Column(String(32), nullable=False))
    sender_id: str = Field(sa_column=Column(String(128), nullable=False))
    sender_name: str = Field(sa_column=Column(String(255), nullable=False))
    target_member_ids_json: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    reply_to_message_id: str | None = Field(
        default=None,
        sa_column=Column(String(128), nullable=True),
    )
    hop_count: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    body_text: str = Field(
        default="",
        sa_column=Column(Text, nullable=False, server_default=text("''")),
    )
    attachments_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )
