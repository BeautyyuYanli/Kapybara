"""Authoritative SQLModel definitions for all 15 ``kaly_*`` PostgreSQL tables.

Invariants enforced by this schema (LD-4 / LD-6 / LD-7 / LD-11 / LD-12):
- All timestamps are UTC ``TIMESTAMPTZ`` and all structured blobs are ``JSONB``.
- Zero plaintext API keys, tokens, or signing secrets are ever stored here.
- ``ResourceGroup`` is strictly flat (no ``parent_resource_group_id``);
  ``credit_pool_group_id`` exists solely for optional anti-loop quota pooling.
- ``Channel`` is a single homogeneous scoped bus (no ``kind``, ``owner_thread_id``,
  or ``human_chat_enabled``); every ``Thread`` binds immutably to a same-group
  ``channel_id`` and registers an explicit role in ``kaly_channel_members``.
- ``Machine`` stores immutable ``ownership_mode`` (``managed | attached``) and
  honest 4-state logical lifecycle (``active | retired | destroyed | detached``),
  never underlying physical power/sleep state, plus non-cascading provenance
  (``parent_machine_id``, ``base_snapshot_id``) and open ``backend_type`` TEXT.
- ``MachineSnapshot`` stores pure logical immutable fork point metadata
  (implementation-agnostic) decoupled from source ``Machine`` lifetime.
- ``kaly_channel_messages.search_vector`` is a PostgreSQL stored generated
  ``TSVECTOR`` column indexed with GIN for permission-scoped full-text search.

Domain ``Literal`` aliases serve as the single source of truth for both runtime
validation sets and SQL ``CHECK (... IN (...))`` constraints. Schema changes
must stay synchronized with ``apps/kaly/server/migrations/versions/``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, get_args

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlmodel import Field, SQLModel

# ---------------------------------------------------------------------------
# Domain Literal types (single source of truth for CHECK clauses & runtime sets)
# ---------------------------------------------------------------------------

ResourceGroupStatus = Literal["active", "retired"]
MachineAccessMode = Literal["concurrent", "exclusive_shell"]
MachineOwnershipMode = Literal["managed", "attached"]
MachineStatus = Literal["active", "retired", "destroyed", "detached"]
SnapshotFidelity = Literal["memory_and_fs", "filesystem_only"]
ChannelStatus = Literal["active", "archived"]
ChannelDispatchPolicy = Literal["mention_only", "moderator", "broadcast"]
ThreadStatus = Literal["idle", "running", "interrupted", "archived"]
ThreadAddressingMode = Literal["strict_addressed", "implicit_default_recipient"]
MountPermissions = Literal["rw", "ro"]
ThreadChannelRole = Literal["member", "moderator", "direct"]
ChannelMemberRole = Literal[
    "member", "moderator", "direct", "chat_user", "observer", "external_sender"
]
MessageKind = Literal["chat", "action_card", "actor_signal", "system"]
MessageOrigin = Literal["user", "notification", "automation"]
DeliveryKind = Literal["message", "execute_approved_action", "action_denied"]
DeliveryWhen = Literal["now", "after_turn", "when_idle", "interrupt"]
DeliveryStatus = Literal["pending", "consumed", "withdrawn", "dropped"]
ControlSignalKind = Literal["cancel", "compact", "revocation_check", "rebuild_context"]
ControlSignalStatus = Literal["pending", "consumed", "expired"]
CheckpointLocality = Literal["control_plane", "machine_local"]
HarnessType = Literal["pydantic_ai", "oar"]
CheckpointState = Literal["complete", "interrupted", "invalidated"]
ToolIdempotencyClass = Literal["idempotent", "non_idempotent", "read_only"]
ToolEffectStatus = Literal["started", "completed", "failed", "interrupted"]
PendingActionStatus = Literal[
    "pending", "approved", "denied", "cancelled", "executed", "rejected_by_config_change"
]
TombstoneScopeType = Literal["namespace", "resource_group"]


def _literal_set(literal_type: Any) -> frozenset[str]:
    return frozenset(get_args(literal_type))


def _in_check(column_sql: str, literal_type: Any, name: str) -> sa.CheckConstraint:
    quoted = ", ".join(f"'{val}'" for val in get_args(literal_type))
    return sa.CheckConstraint(f"{column_sql} IN ({quoted})", name=name)


VALID_MACHINE_ACCESS_MODES: frozenset[str] = _literal_set(MachineAccessMode)
VALID_MACHINE_OWNERSHIP_MODES: frozenset[str] = _literal_set(MachineOwnershipMode)
VALID_MACHINE_STATUSES: frozenset[str] = _literal_set(MachineStatus)
VALID_SNAPSHOT_FIDELITIES: frozenset[str] = _literal_set(SnapshotFidelity)
VALID_CHANNEL_DISPATCH_POLICIES: frozenset[str] = _literal_set(ChannelDispatchPolicy)
VALID_THREAD_ADDRESSING_MODES: frozenset[str] = _literal_set(ThreadAddressingMode)
VALID_MOUNT_PERMISSIONS: frozenset[str] = _literal_set(MountPermissions)
VALID_THREAD_CHANNEL_ROLES: frozenset[str] = _literal_set(ThreadChannelRole)
VALID_CHANNEL_MEMBER_ROLES: frozenset[str] = _literal_set(ChannelMemberRole)
VALID_MESSAGE_KINDS: frozenset[str] = _literal_set(MessageKind)
VALID_MESSAGE_ORIGINS: frozenset[str] = _literal_set(MessageOrigin)
VALID_DELIVERY_KINDS: frozenset[str] = _literal_set(DeliveryKind)
VALID_DELIVERY_WHEN: frozenset[str] = _literal_set(DeliveryWhen)
VALID_CONTROL_SIGNAL_KINDS: frozenset[str] = _literal_set(ControlSignalKind)
VALID_CHECKPOINT_LOCALITIES: frozenset[str] = _literal_set(CheckpointLocality)
VALID_HARNESS_TYPES: frozenset[str] = _literal_set(HarnessType)
VALID_CHECKPOINT_STATES: frozenset[str] = _literal_set(CheckpointState)
VALID_TOOL_IDEMPOTENCY_CLASSES: frozenset[str] = _literal_set(ToolIdempotencyClass)
VALID_TOOL_EFFECT_STATUSES: frozenset[str] = _literal_set(ToolEffectStatus)
VALID_PENDING_ACTION_STATUSES: frozenset[str] = _literal_set(PendingActionStatus)
VALID_TOMBSTONE_SCOPE_TYPES: frozenset[str] = _literal_set(TombstoneScopeType)


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# 1. kaly_resource_groups
# ---------------------------------------------------------------------------


class ResourceGroup(SQLModel, table=True):
    """Flat logical fate-sharing lifecycle and anti-loop risk-control boundary."""

    __tablename__ = "kaly_resource_groups"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ResourceGroupStatus, "ck_kaly_rg_status"),
        sa.CheckConstraint(
            "auto_wake_credit_limit IS NULL OR auto_wake_credit_limit >= 0",
            name="ck_kaly_rg_credit_limit_nonneg",
        ),
        sa.CheckConstraint(
            "auto_wake_credits IS NULL OR auto_wake_credits >= 0",
            name="ck_kaly_rg_credits_nonneg",
        ),
        sa.Index("ix_kaly_rg_namespace_status", "namespace", "status"),
    )

    resource_group_id: str = Field(
        sa_column=sa.Column(sa.Text, primary_key=True, nullable=False)
    )
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    status: str = Field(
        default="active",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    auto_wake_credit_limit: int | None = Field(
        default=None, sa_column=sa.Column(sa.Integer, nullable=True)
    )
    auto_wake_credits: int | None = Field(
        default=None, sa_column=sa.Column(sa.Integer, nullable=True)
    )
    # Quota attribution pool only (defaults to own resource_group_id); never a lifecycle parent.
    credit_pool_group_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    auto_wake_paused: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    retired_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 2. kaly_machines
# ---------------------------------------------------------------------------


class Machine(SQLModel, table=True):
    """Purely logical execution and tool space owned by a single ResourceGroup."""

    __tablename__ = "kaly_machines"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("ownership_mode", MachineOwnershipMode, "ck_kaly_machines_ownership_mode"),
        _in_check("access_mode", MachineAccessMode, "ck_kaly_machines_access_mode"),
        _in_check("status", MachineStatus, "ck_kaly_machines_status"),
        sa.CheckConstraint("gc_attempts >= 0", name="ck_kaly_machines_gc_attempts_nonneg"),
        sa.Index("ix_kaly_machines_rg_status", "resource_group_id", "status"),
        sa.Index(
            "ix_kaly_machines_backend_status_last_used",
            "backend_type",
            "status",
            "last_used_at",
        ),
        sa.Index("ix_kaly_machines_ns_status", "namespace", "status"),
        sa.Index(
            "ix_kaly_machines_retired_gc",
            "next_gc_at",
            postgresql_where=sa.text("status = 'retired'"),
        ),
    )

    machine_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id"),
            nullable=False,
        )
    )
    # Open backend identifier aligned with OpenSOL (never a closed enum).
    backend_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    ownership_mode: str = Field(
        default="managed",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'managed'")),
    )
    machine_ref: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    # Non-cascading provenance fields (destroying parent/snapshot never breaks derived machines).
    parent_machine_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    base_snapshot_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    access_mode: str = Field(
        default="concurrent",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'concurrent'")),
    )
    allow_cross_group_mount: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    status: str = Field(
        default="active",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    last_used_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    awake_until: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    gc_attempts: int = Field(
        default=0,
        sa_column=sa.Column(sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    gc_last_error: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    next_gc_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    retired_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    destroyed_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    detached_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 3. kaly_channels
# ---------------------------------------------------------------------------


class Channel(SQLModel, table=True):
    """Single homogeneous scoped durable message bus owned by a ResourceGroup."""

    __tablename__ = "kaly_channels"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ChannelStatus, "ck_kaly_channels_status"),
        _in_check(
            "dispatch_policy", ChannelDispatchPolicy, "ck_kaly_channels_dispatch_policy"
        ),
        sa.CheckConstraint("last_seq >= 0", name="ck_kaly_channels_last_seq_nonneg"),
        sa.Index("ix_kaly_channels_rg_status", "resource_group_id", "status"),
        sa.Index("ix_kaly_channels_ns_status", "namespace", "status"),
    )

    channel_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id"),
            nullable=False,
        )
    )
    status: str = Field(
        default="active",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    dispatch_policy: str = Field(
        default="mention_only",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'mention_only'")),
    )
    default_responder: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    last_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    archived_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 4. kaly_threads
# ---------------------------------------------------------------------------


class Thread(SQLModel, table=True):
    """Stable logical execution identity bound N:1 to an immutable same-group Channel."""

    __tablename__ = "kaly_threads"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ThreadStatus, "ck_kaly_threads_status"),
        _in_check(
            "addressing_mode", ThreadAddressingMode, "ck_kaly_threads_addressing_mode"
        ),
        sa.CheckConstraint(
            "last_consumed_channel_seq >= 0",
            name="ck_kaly_threads_last_consumed_seq_nonneg",
        ),
        sa.CheckConstraint("fencing_token >= 0", name="ck_kaly_threads_fencing_token_nonneg"),
        sa.CheckConstraint("last_seq >= 0", name="ck_kaly_threads_last_seq_nonneg"),
        sa.Index("ix_kaly_threads_rg", "resource_group_id"),
        sa.Index("ix_kaly_threads_channel", "channel_id"),
        sa.Index("ix_kaly_threads_ns_profile", "namespace", "profile_id"),
        sa.Index(
            "ix_kaly_threads_pending_wake",
            "wake_requested_at",
            postgresql_where=sa.text("has_pending_work"),
        ),
        sa.Index(
            "ix_kaly_threads_running_lease",
            "lease_expires_at",
            postgresql_where=sa.text("status = 'running'"),
        ),
    )

    thread_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    profile_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id"),
            nullable=False,
        )
    )
    channel_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channels.channel_id"),
            nullable=False,
        )
    )
    last_consumed_channel_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    status: str = Field(
        default="idle",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'idle'")),
    )
    has_pending_work: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    wake_requested_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    next_wake_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    addressing_mode: str = Field(
        default="strict_addressed",
        sa_column=sa.Column(
            sa.Text, nullable=False, server_default=sa.text("'strict_addressed'")
        ),
    )
    last_config_hash: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    harness_config: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB, nullable=True)
    )
    # Standalone non-secret runtime_config only; must never contain plaintext credentials.
    inline_runtime_config: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB, nullable=True)
    )
    lease_owner: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    lease_expires_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    fencing_token: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    last_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    archived_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 5. kaly_thread_machines
# ---------------------------------------------------------------------------


class ThreadMachine(SQLModel, table=True):
    """M:N mount join table binding Threads to logical Machines."""

    __tablename__ = "kaly_thread_machines"  # type: ignore[assignment]
    __table_args__ = (
        sa.UniqueConstraint("thread_id", "alias", name="uq_kaly_tm_thread_alias"),
        _in_check("permissions", MountPermissions, "ck_kaly_tm_permissions"),
        sa.CheckConstraint(
            "NOT is_execution_host OR permissions = 'rw'",
            name="ck_kaly_tm_exec_host_rw",
        ),
        sa.Index(
            "uq_kaly_tm_one_exec_host_per_thread",
            "thread_id",
            unique=True,
            postgresql_where=sa.text("is_execution_host"),
        ),
        sa.Index("ix_kaly_tm_machine", "machine_id"),
    )

    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        )
    )
    machine_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_machines.machine_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        )
    )
    alias: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    is_default: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    is_execution_host: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    permissions: str = Field(
        default="rw",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'rw'")),
    )
    mounted_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 6. kaly_channel_members
# ---------------------------------------------------------------------------


class ChannelMember(SQLModel, table=True):
    """Explicit Channel subscription and routing permission roles."""

    __tablename__ = "kaly_channel_members"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("role", ChannelMemberRole, "ck_kaly_cm_role"),
        sa.Index("ix_kaly_cm_actor", "actor_kind", "actor_id"),
    )

    channel_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channels.channel_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        )
    )
    actor_kind: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    actor_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    role: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 7. kaly_channel_messages
# ---------------------------------------------------------------------------


class ChannelMessage(SQLModel, table=True):
    """Immutable structured Channel record stream with PostgreSQL FTS vector."""

    __tablename__ = "kaly_channel_messages"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("seq > 0", name="ck_kaly_cmsg_seq_pos"),
        _in_check("message_kind", MessageKind, "ck_kaly_cmsg_kind"),
        _in_check("origin", MessageOrigin, "ck_kaly_cmsg_origin"),
        sa.UniqueConstraint("channel_id", "seq", name="uq_kaly_cmsg_channel_seq"),
        sa.UniqueConstraint("idempotency_key", name="uq_kaly_cmsg_idempotency_key"),
        sa.Index("ix_kaly_cmsg_search_vector", "search_vector", postgresql_using="gin"),
        sa.Index("ix_kaly_cmsg_channel_kind_seq", "channel_id", "message_kind", "seq"),
    )

    message_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    channel_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channels.channel_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    seq: int = Field(sa_column=sa.Column(sa.BigInteger, nullable=False))
    idempotency_key: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    message_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    from_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    from_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    from_display_name: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    to_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    to_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    origin: str = Field(
        default="user",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'user'")),
    )
    causation_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    correlation_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    target_message_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    body_text: str = Field(
        default="",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("''")),
    )
    attachments_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    search_vector: Any | None = Field(
        default=None,
        sa_column=sa.Column(
            TSVECTOR,
            sa.Computed("to_tsvector('simple', coalesce(body_text, ''))", persisted=True),
            nullable=True,
        ),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 8. kaly_inbox_deliveries
# ---------------------------------------------------------------------------


class InboxDelivery(SQLModel, table=True):
    """Lightweight durable delivery queue pointing to ChannelMessages or PendingActions."""

    __tablename__ = "kaly_inbox_deliveries"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("delivery_kind", DeliveryKind, "ck_kaly_inbox_delivery_kind"),
        _in_check('"when"', DeliveryWhen, "ck_kaly_inbox_when"),
        _in_check("status", DeliveryStatus, "ck_kaly_inbox_status"),
        sa.Index(
            "ix_kaly_inbox_thread_status_prio_created",
            "target_thread_id",
            "status",
            "priority",
            "created_at",
        ),
        sa.Index("ix_kaly_inbox_thread_input", "target_thread_id", "input_id"),
    )

    delivery_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    target_thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    channel_message_id: str | None = Field(
        default=None,
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channel_messages.message_id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    action_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    delivery_kind: str = Field(
        default="message",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'message'")),
    )
    input_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    when: str = Field(
        default="now",
        sa_column=sa.Column("when", sa.Text, nullable=False, server_default=sa.text("'now'")),
    )
    priority: int = Field(
        default=0,
        sa_column=sa.Column(sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    drop_reason: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    consumed_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 9. kaly_control_signals
# ---------------------------------------------------------------------------


class ControlSignal(SQLModel, table=True):
    """Cross-process control intents persisted by Gateway and consumed by Workers."""

    __tablename__ = "kaly_control_signals"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("kind", ControlSignalKind, "ck_kaly_ctrl_kind"),
        _in_check("status", ControlSignalStatus, "ck_kaly_ctrl_status"),
        sa.Index("ix_kaly_ctrl_thread_status_created", "thread_id", "status", "created_at"),
    )

    signal_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    payload_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    consumed_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 10. kaly_thread_events
# ---------------------------------------------------------------------------


class ThreadEvent(SQLModel, table=True):
    """Monotonic per-Thread execution observation and control fact stream."""

    __tablename__ = "kaly_thread_events"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("seq > 0", name="ck_kaly_tev_seq_pos"),
        sa.UniqueConstraint("thread_id", "seq", name="uq_kaly_tev_thread_seq"),
        sa.Index("ix_kaly_tev_thread_turn", "thread_id", "turn_id"),
    )

    event_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    seq: int = Field(sa_column=sa.Column(sa.BigInteger, nullable=False))
    turn_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    causation_message_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    event_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    payload_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 11. kaly_thread_checkpoints
# ---------------------------------------------------------------------------


class ThreadCheckpoint(SQLModel, table=True):
    """Disposable physical execution state supporting control_plane and machine_local localities."""

    __tablename__ = "kaly_thread_checkpoints"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("checkpoint_seq > 0", name="ck_kaly_chk_seq_pos"),
        _in_check("locality", CheckpointLocality, "ck_kaly_chk_locality"),
        _in_check("harness_type", HarnessType, "ck_kaly_chk_harness_type"),
        _in_check("state", CheckpointState, "ck_kaly_chk_state"),
        sa.CheckConstraint(
            "last_consumed_channel_seq >= 0",
            name="ck_kaly_chk_last_consumed_nonneg",
        ),
        sa.CheckConstraint(
            "(locality = 'control_plane' AND host_machine_id IS NULL) "
            "OR locality = 'machine_local'",
            name="ck_kaly_chk_locality_host",
        ),
        sa.UniqueConstraint("thread_id", "checkpoint_seq", name="uq_kaly_chk_thread_seq"),
        sa.Index("ix_kaly_chk_host_machine", "host_machine_id"),
    )

    checkpoint_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    checkpoint_seq: int = Field(sa_column=sa.Column(sa.BigInteger, nullable=False))
    locality: str = Field(
        default="control_plane",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'control_plane'")),
    )
    harness_type: str = Field(
        default="pydantic_ai",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pydantic_ai'")),
    )
    state: str = Field(
        default="complete",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'complete'")),
    )
    config_hash: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    last_consumed_channel_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    snapshot_payload: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB, nullable=True)
    )
    oar_runtime: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    harness_session_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    host_machine_id: str | None = Field(
        default=None,
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_machines.machine_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    session_dir: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    invalidated_reason: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    last_machine_state_digest: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 12. kaly_tool_effects
# ---------------------------------------------------------------------------


class ToolEffect(SQLModel, table=True):
    """Two-phase tool side-effect ledger preventing silent non-idempotent replay."""

    __tablename__ = "kaly_tool_effects"  # type: ignore[assignment]
    __table_args__ = (
        _in_check(
            "idempotency_class", ToolIdempotencyClass, "ck_kaly_teff_idempotency_class"
        ),
        _in_check("status", ToolEffectStatus, "ck_kaly_teff_status"),
        sa.UniqueConstraint("thread_id", "tool_call_id", name="uq_kaly_teff_thread_call"),
        sa.Index("ix_kaly_teff_thread_status", "thread_id", "status"),
    )

    effect_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    tool_call_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    turn_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    tool_name: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    idempotency_class: str = Field(
        default="non_idempotent",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'non_idempotent'")),
    )
    status: str = Field(
        default="started",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'started'")),
    )
    result_summary: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


# ---------------------------------------------------------------------------
# 13. kaly_pending_actions
# ---------------------------------------------------------------------------


class PendingAction(SQLModel, table=True):
    """Non-blocking high-risk tool approval ledger with active deduplication (LD-2)."""

    __tablename__ = "kaly_pending_actions"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", PendingActionStatus, "ck_kaly_pa_status"),
        sa.Index(
            "ix_kaly_pa_thread_tool_hash_status",
            "thread_id",
            "tool_name",
            "args_hash",
            "status",
        ),
        sa.Index(
            "uq_kaly_pending_actions_active_dedup",
            "thread_id",
            "tool_name",
            "args_hash",
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        ),
    )

    action_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    turn_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    tool_call_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    tool_name: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    args_hash: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    validated_args: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    override_args: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB, nullable=True)
    )
    answered_by: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    channel_message_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    resolved_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 14. kaly_tombstones
# ---------------------------------------------------------------------------


class Tombstone(SQLModel, table=True):
    """Native-dimension Stage 3 physical purge fences (namespace | resource_group)."""

    __tablename__ = "kaly_tombstones"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("scope_type", TombstoneScopeType, "ck_kaly_tombstones_scope_type"),
    )

    scope_type: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    scope_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    reason: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    purged_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 15. kaly_snapshots
# ---------------------------------------------------------------------------


class MachineSnapshot(SQLModel, table=True):
    """Pure logical immutable fork point decoupled from source Machine lifetime."""

    __tablename__ = "kaly_snapshots"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("actual_fidelity", SnapshotFidelity, "ck_kaly_snapshots_fidelity"),
        sa.Index("ix_kaly_snapshots_ns_rg", "namespace", "resource_group_id"),
        sa.Index("ix_kaly_snapshots_source", "source_machine_id"),
    )

    snapshot_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    # Non-cascading provenance: destroying the source Machine never breaks the Snapshot.
    source_machine_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    backend_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    snapshot_ref: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    actual_fidelity: str = Field(
        default="filesystem_only",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'filesystem_only'")),
    )
    label: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


target_metadata = SQLModel.metadata

__all__ = [
    "VALID_CHANNEL_DISPATCH_POLICIES",
    "VALID_CHANNEL_MEMBER_ROLES",
    "VALID_CHECKPOINT_LOCALITIES",
    "VALID_CHECKPOINT_STATES",
    "VALID_CONTROL_SIGNAL_KINDS",
    "VALID_DELIVERY_KINDS",
    "VALID_DELIVERY_WHEN",
    "VALID_HARNESS_TYPES",
    "VALID_MACHINE_ACCESS_MODES",
    "VALID_MACHINE_OWNERSHIP_MODES",
    "VALID_MACHINE_STATUSES",
    "VALID_MESSAGE_KINDS",
    "VALID_MESSAGE_ORIGINS",
    "VALID_MOUNT_PERMISSIONS",
    "VALID_PENDING_ACTION_STATUSES",
    "VALID_SNAPSHOT_FIDELITIES",
    "VALID_THREAD_ADDRESSING_MODES",
    "VALID_THREAD_CHANNEL_ROLES",
    "VALID_TOMBSTONE_SCOPE_TYPES",
    "VALID_TOOL_EFFECT_STATUSES",
    "VALID_TOOL_IDEMPOTENCY_CLASSES",
    "Channel",
    "ChannelDispatchPolicy",
    "ChannelMember",
    "ChannelMemberRole",
    "ChannelMessage",
    "ChannelStatus",
    "CheckpointLocality",
    "CheckpointState",
    "ControlSignal",
    "ControlSignalKind",
    "ControlSignalStatus",
    "DeliveryKind",
    "DeliveryStatus",
    "DeliveryWhen",
    "HarnessType",
    "InboxDelivery",
    "Machine",
    "MachineAccessMode",
    "MachineOwnershipMode",
    "MachineSnapshot",
    "MachineStatus",
    "MessageKind",
    "MessageOrigin",
    "MountPermissions",
    "PendingAction",
    "PendingActionStatus",
    "ResourceGroup",
    "ResourceGroupStatus",
    "SnapshotFidelity",
    "Thread",
    "ThreadAddressingMode",
    "ThreadChannelRole",
    "ThreadCheckpoint",
    "ThreadEvent",
    "ThreadMachine",
    "ThreadStatus",
    "Tombstone",
    "TombstoneScopeType",
    "ToolEffect",
    "ToolEffectStatus",
    "ToolIdempotencyClass",
    "target_metadata",
]
