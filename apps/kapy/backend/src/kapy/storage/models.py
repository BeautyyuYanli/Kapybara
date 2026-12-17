"""SQLModel table definitions and deterministic agent snapshot hashing.

Kapy's independent database stores strictly four Kapy-owned tables:
``kapy_providers``, ``kapy_machine_profiles``, ``kapy_agents``, and
``kapy_channel_bookmarks``. Kaly messages, thread events, checkpoints, and
machine runtime state are never persisted or duplicated here.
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
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    text,
)
from sqlmodel import Field, SQLModel

PROVIDER_ID_PREFIX = "prov"
MACHINE_PROFILE_ID_PREFIX = "mp"
AGENT_ID_PREFIX = "agt"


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
    """SQLAlchemy type ensuring timezone-aware UTC datetimes on PG and SQLite.

    PostgreSQL natively preserves UTC offsets on ``TIMESTAMPTZ`` columns, while
    SQLite returns naive datetime objects. Normalizing on both bind and result
    keeps timestamp behavior identical across both dialects.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        return _ensure_utc(value)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return _ensure_utc(value)


def compute_agent_snapshot_hash(
    *,
    provider_id: str,
    model: str,
    harness: str,
    machine_profile_id: str | None,
    system_prompt: str,
    tool_policies_json: Mapping[str, Any],
    mcp_servers_json: Sequence[Mapping[str, Any]],
) -> str:
    """Compute the deterministic ``sha256:<digest>`` for an agent's config.

    Returned as ``config_hash`` from ``POST /internal/kaly/wake-admission``
    so Kaly detects turn-boundary configuration changes (LD-9) solely from
    execution-affecting fields.
    """
    payload = {
        "provider_id": provider_id,
        "model": model,
        "harness": harness,
        "machine_profile_id": machine_profile_id,
        "system_prompt": system_prompt,
        "tool_policies": tool_policies_json,
        "mcp_servers": list(mcp_servers_json),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class KapyProvider(SQLModel, table=True):
    """LLM provider configuration owned by Kapy.

    ``api_key_ref`` stores only a reference (``env://...`` or ``file://...``)
    or a protected value (``enc:v1:...`` / ``plain:...``) managed exclusively
    through ``SecretManager``.
    """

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
    """Three-part orthogonal OpenSOL machine backend profile template owned by Kapy."""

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
    daemon_dial_json: dict[str, Any] = Field(
        default_factory=lambda: {"mode": "none"},
        sa_column=Column(JSON, nullable=False, server_default=text("""'{"mode":"none"}'""")),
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
    """Agent preset owned by Kapy and passed to Kaly as opaque ``profile_id``.

    ``active_snapshot_hash`` must be recomputed via ``recompute_snapshot_hash()``
    on every create or update affecting execution configuration (including when
    a referenced machine profile is deleted).
    """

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
    harness: str = Field(
        default="pydantic_ai",
        sa_column=Column(String(64), nullable=False, server_default=text("'pydantic_ai'")),
    )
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
        """Recompute and assign ``active_snapshot_hash`` from current execution fields."""
        self.active_snapshot_hash = compute_agent_snapshot_hash(
            provider_id=self.provider_id,
            model=self.model,
            harness=self.harness,
            machine_profile_id=self.machine_profile_id,
            system_prompt=self.system_prompt,
            tool_policies_json=self.tool_policies_json,
            mcp_servers_json=self.mcp_servers_json,
        )
        return self.active_snapshot_hash


class KapyChannelBookmark(SQLModel, table=True):
    """Thin UI sidebar navigation bookmark for a Kaly Channel.

    Intentionally stores only ``channel_id``, ``resource_group_id``, ``title``,
    and timestamps—never message contents, thread states, or runtime events.
    """

    __tablename__ = "kapy_channel_bookmarks"

    channel_id: str = Field(sa_column=Column(String(128), primary_key=True))
    resource_group_id: str = Field(
        sa_column=Column(String(128), nullable=False, index=True),
    )
    title: str = Field(
        default="",
        sa_column=Column(String(255), nullable=False, server_default=text("''")),
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(UTCDateTime(), nullable=False),
    )
