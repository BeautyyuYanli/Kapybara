"""Authoritative SQLModel definitions for all 18 ``kaly_*`` PostgreSQL tables.

Invariants enforced by this schema (LD-2 / LD-3 / LD-4 / LD-5 / LD-6 / LD-7 / LD-11 / LD-12):
- All timestamps are UTC ``TIMESTAMPTZ`` and all structured blobs are ``JSONB``.
- Zero plaintext API keys, tokens, or signing secrets are ever stored here.
- ``namespace`` is the sole isolation / tenant boundary; ``ResourceGroup`` is
  strictly a flat fate-sharing lifecycle and anti-loop credit identifier
  (no ``parent_resource_group_id``, never a permission boundary).
- ``Channel``, ``Switchboard`` (``Switchboard v1``), and ``Thread`` are peer
  runtime primitives under flat ``ResourceGroup``s:
  - ``Channel`` is a pure homogeneous durable message bus (zero built-in
    system members, zero ``message_kind`` split, all messages visible to all
    members, structured ``to_members`` / ``reply_to`` addressing, ``stream_id``
    correlation, causal ``hop_count``, and persisted ``woken_members``).
  - ``Switchboard v1`` (``kaly_switchboard_endpoints``,
    ``kaly_switchboard_sources``, ``kaly_switchboard_inbox``) owns
    ``source_id``-isolated duplex lines and self-contained ``Priority × Timeline``
    inbound scheduling (``low | normal | high``, ``inbox_seq``, ``arrived_at``,
    ``due_at``) with zero foreign keys to ``kaly_channel_messages``.
  - ``Thread`` is a standalone execution actor plugging into one
    ``SwitchboardEndpoint`` (``"thread:<thread_id>"``) and mounting ``0..N``
    same-namespace ``Machine``s (``kaly_thread_machines``).
  - ``kaly_thread_events`` is the faithful monotonic per-Thread execution
    trajectory and control fact ledger (``input_ingested``, ``reply_committed``,
    and lifecycle/step records), folded into ``kaly_thread_checkpoints`` via
    ``last_folded_event_seq``.
  - ``kaly_member_callbacks`` and ``kaly_member_callback_deliveries`` back
    zero-delay Worker-driven signed HTTP webhooks for non-``thread`` members
    without storing signing secrets in PostgreSQL.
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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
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
ChannelDispatchPolicy = Literal["targeted", "moderator", "broadcast"]
ThreadStatus = Literal["idle", "running", "interrupted", "archived"]
MountPermissions = Literal["rw", "ro"]
ChannelMemberRole = Literal["member", "moderator", "observer"]
ChannelWakePriority = Literal["normal", "high"]
ChannelAmbientDelivery = Literal["context_on_wake", "low", "none"]
SwitchboardEndpointStatus = Literal["active", "retired"]
SwitchboardProtocolVersion = Literal["v1"]
SwitchboardSinkKind = Literal["direct", "channel"]
SwitchboardPriority = Literal["low", "normal", "high"]
SwitchboardItemStatus = Literal["pending", "consumed", "withdrawn", "dropped"]
ControlSignalKind = Literal["cancel", "compact", "revocation_check", "rebuild_context"]
ControlSignalStatus = Literal["pending", "consumed", "expired"]
CheckpointLocality = Literal["control_plane", "machine_local"]
HarnessType = Literal["pydantic_ai", "oar"]
CheckpointState = Literal["complete", "interrupted", "invalidated"]
ToolIdempotencyClass = Literal["idempotent", "non_idempotent", "read_only"]
ToolEffectStatus = Literal["started", "completed", "failed", "interrupted"]
TombstoneScopeType = Literal["namespace", "resource_group"]
MemberCallbackMode = Literal["wake", "all"]
MemberCallbackTrigger = Literal["wake", "message"]
MemberCallbackDeliveryStatus = Literal["pending", "delivering", "delivered", "failed", "dropped"]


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
VALID_MOUNT_PERMISSIONS: frozenset[str] = _literal_set(MountPermissions)
VALID_CHANNEL_MEMBER_ROLES: frozenset[str] = _literal_set(ChannelMemberRole)
VALID_CHANNEL_WAKE_PRIORITIES: frozenset[str] = _literal_set(ChannelWakePriority)
VALID_CHANNEL_AMBIENT_DELIVERIES: frozenset[str] = _literal_set(ChannelAmbientDelivery)
WRITABLE_CHANNEL_ROLES: frozenset[str] = frozenset({"member", "moderator"})
VALID_SWITCHBOARD_ENDPOINT_STATUSES: frozenset[str] = _literal_set(SwitchboardEndpointStatus)
VALID_SWITCHBOARD_PROTOCOL_VERSIONS: frozenset[str] = _literal_set(SwitchboardProtocolVersion)
VALID_SWITCHBOARD_SINK_KINDS: frozenset[str] = _literal_set(SwitchboardSinkKind)
VALID_SWITCHBOARD_PRIORITIES: frozenset[str] = _literal_set(SwitchboardPriority)
VALID_SWITCHBOARD_ITEM_STATUSES: frozenset[str] = _literal_set(SwitchboardItemStatus)
VALID_CONTROL_SIGNAL_KINDS: frozenset[str] = _literal_set(ControlSignalKind)
VALID_CHECKPOINT_LOCALITIES: frozenset[str] = _literal_set(CheckpointLocality)
VALID_HARNESS_TYPES: frozenset[str] = _literal_set(HarnessType)
VALID_CHECKPOINT_STATES: frozenset[str] = _literal_set(CheckpointState)
VALID_TOOL_IDEMPOTENCY_CLASSES: frozenset[str] = _literal_set(ToolIdempotencyClass)
VALID_TOOL_EFFECT_STATUSES: frozenset[str] = _literal_set(ToolEffectStatus)
VALID_TOMBSTONE_SCOPE_TYPES: frozenset[str] = _literal_set(TombstoneScopeType)
VALID_MEMBER_CALLBACK_MODES: frozenset[str] = _literal_set(MemberCallbackMode)
VALID_MEMBER_CALLBACK_TRIGGERS: frozenset[str] = _literal_set(MemberCallbackTrigger)
VALID_MEMBER_CALLBACK_DELIVERY_STATUSES: frozenset[str] = _literal_set(
    MemberCallbackDeliveryStatus
)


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
        default="targeted",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'targeted'")),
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
    """Standalone logical execution actor owned by a single ResourceGroup.

    Participates in ``0..N`` same-namespace ``Channel``s via
    ``kaly_channel_members`` and mounts ``0..N`` same-namespace ``Machine``s
    via ``kaly_thread_machines``.
    """

    __tablename__ = "kaly_threads"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ThreadStatus, "ck_kaly_threads_status"),
        sa.CheckConstraint("fencing_token >= 0", name="ck_kaly_threads_fencing_token_nonneg"),
        sa.CheckConstraint("last_seq >= 0", name="ck_kaly_threads_last_seq_nonneg"),
        sa.Index("ix_kaly_threads_rg", "resource_group_id"),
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
    """Unified polymorphic M:N Channel participation, write gate, and wake edge."""

    __tablename__ = "kaly_channel_members"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("role", ChannelMemberRole, "ck_kaly_cm_role"),
        _in_check("wake_priority", ChannelWakePriority, "ck_kaly_cm_wake_priority"),
        _in_check("ambient_delivery", ChannelAmbientDelivery, "ck_kaly_cm_ambient_delivery"),
        # Explicit `thread_id IS NOT NULL` guards against SQL three-valued logic
        # (a NULL `thread_id` would otherwise evaluate `thread_id = actor_id` to UNKNOWN
        # and satisfy CHECK when `actor_kind = 'thread'`).
        sa.CheckConstraint(
            "(actor_kind = 'thread' AND thread_id IS NOT NULL AND thread_id = actor_id) "
            "OR (actor_kind <> 'thread' AND thread_id IS NULL)",
            name="ck_kaly_cm_thread_fk",
        ),
        sa.CheckConstraint(
            "NOT auto_wake OR role IN ('member', 'moderator')",
            name="ck_kaly_cm_auto_wake",
        ),
        sa.CheckConstraint(
            "last_consumed_seq >= 0",
            name="ck_kaly_cm_last_consumed_nonneg",
        ),
        sa.Index(
            "ix_kaly_cm_thread",
            "thread_id",
            postgresql_where=sa.text("thread_id IS NOT NULL"),
        ),
        sa.Index("ix_kaly_cm_actor", "actor_kind", "actor_id", "channel_id"),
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
    thread_id: str | None = Field(
        default=None,
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    role: str = Field(
        default="member",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'member'")),
    )
    auto_wake: bool = Field(
        default=False,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    wake_priority: str = Field(
        default="normal",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'normal'")),
    )
    ambient_delivery: str = Field(
        default="context_on_wake",
        sa_column=sa.Column(
            sa.Text, nullable=False, server_default=sa.text("'context_on_wake'")
        ),
    )
    last_consumed_seq: int = Field(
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


# ---------------------------------------------------------------------------
# 7. kaly_channel_messages
# ---------------------------------------------------------------------------


class ChannelMessage(SQLModel, table=True):
    """Immutable homogeneous Channel message stream with structured addressing and FTS."""

    __tablename__ = "kaly_channel_messages"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("seq > 0", name="ck_kaly_cmsg_seq_pos"),
        sa.CheckConstraint("hop_count >= 0", name="ck_kaly_cmsg_hop_nonneg"),
        sa.UniqueConstraint("channel_id", "seq", name="uq_kaly_cmsg_channel_seq"),
        sa.UniqueConstraint("idempotency_key", name="uq_kaly_cmsg_idempotency_key"),
        sa.Index("ix_kaly_cmsg_search_vector", "search_vector", postgresql_using="gin"),
        sa.Index("ix_kaly_cmsg_to", "to_members", postgresql_using="gin"),
        sa.Index(
            "ix_kaly_cmsg_channel_reply_to",
            "channel_id",
            "reply_to",
            postgresql_where=sa.text("reply_to IS NOT NULL"),
        ),
        sa.Index("ix_kaly_cmsg_woken_members", "woken_members", postgresql_using="gin"),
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
    from_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    from_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    from_display_name: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    to_members: list[str] = Field(
        default_factory=list,
        sa_column=sa.Column(
            ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    reply_to: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    stream_id: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    hop_count: int = Field(
        default=0,
        sa_column=sa.Column(sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    woken_members: list[str] = Field(
        default_factory=list,
        sa_column=sa.Column(
            ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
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
# 8. kaly_switchboard_endpoints (Switchboard v1)
# ---------------------------------------------------------------------------


class SwitchboardEndpoint(SQLModel, table=True):
    """Standalone ``Switchboard v1`` consumer endpoint owning timeline & defer settings."""

    __tablename__ = "kaly_switchboard_endpoints"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", SwitchboardEndpointStatus, "ck_kaly_swep_status"),
        _in_check(
            "protocol_version", SwitchboardProtocolVersion, "ck_kaly_swep_protocol_version"
        ),
        sa.CheckConstraint("last_inbox_seq >= 0", name="ck_kaly_swep_last_inbox_seq_nonneg"),
        sa.CheckConstraint(
            "max_consumed_inbox_seq >= 0", name="ck_kaly_swep_max_consumed_seq_nonneg"
        ),
        sa.CheckConstraint(
            "low_max_defer_seconds IS NULL OR low_max_defer_seconds > 0",
            name="ck_kaly_swep_low_max_defer_pos",
        ),
        sa.UniqueConstraint("consumer_kind", "consumer_id", name="uq_kaly_swep_consumer"),
        sa.Index("ix_kaly_swep_rg_status", "resource_group_id", "status"),
    )

    endpoint_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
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
    consumer_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    consumer_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    status: str = Field(
        default="active",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    protocol_version: str = Field(
        default="v1",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'v1'")),
    )
    last_inbox_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    max_consumed_inbox_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    low_max_defer_seconds: int | None = Field(
        default=None,
        sa_column=sa.Column(sa.Integer, nullable=True),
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
# 9. kaly_switchboard_sources (Switchboard v1)
# ---------------------------------------------------------------------------


class SwitchboardSource(SQLModel, table=True):
    """Bound ``source_id`` duplex communication line on a ``SwitchboardEndpoint``."""

    __tablename__ = "kaly_switchboard_sources"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("sink_kind", SwitchboardSinkKind, "ck_kaly_swsrc_sink_kind"),
    )

    endpoint_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_switchboard_endpoints.endpoint_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        )
    )
    source_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    display_name: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    writable: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true")),
    )
    coalesce_low: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true")),
    )
    sink_kind: str = Field(
        default="direct",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'direct'")),
    )
    sink_config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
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
# 10. kaly_switchboard_inbox (Switchboard v1)
# ---------------------------------------------------------------------------


class SwitchboardInboxItem(SQLModel, table=True):
    """Self-contained ``Priority × Timeline`` inbound item owned by ``Switchboard v1``."""

    __tablename__ = "kaly_switchboard_inbox"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("inbox_seq > 0", name="ck_kaly_swinb_seq_pos"),
        _in_check("priority", SwitchboardPriority, "ck_kaly_swinb_priority"),
        _in_check("status", SwitchboardItemStatus, "ck_kaly_swinb_status"),
        sa.UniqueConstraint("endpoint_id", "inbox_seq", name="uq_kaly_swinb_endpoint_seq"),
        sa.Index(
            "uq_kaly_swinb_endpoint_idem",
            "endpoint_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        ),
        sa.Index(
            "ix_kaly_swinb_ext_msg",
            "endpoint_id",
            "external_message_id",
            postgresql_where=sa.text("external_message_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_kaly_swinb_pending_src_seq",
            "endpoint_id",
            "source_id",
            "inbox_seq",
            postgresql_where=sa.text("status = 'pending'"),
        ),
        sa.Index(
            "ix_kaly_swinb_pending_due",
            "endpoint_id",
            "due_at",
            "inbox_seq",
            postgresql_where=sa.text("status = 'pending'"),
        ),
    )

    inbox_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    endpoint_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_switchboard_endpoints.endpoint_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    inbox_seq: int = Field(sa_column=sa.Column(sa.BigInteger, nullable=False))
    source_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    priority: str = Field(
        default="normal",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'normal'")),
    )
    arrived_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    due_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    idempotency_key: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    external_message_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.Text, nullable=True)
    )
    sender_label: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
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
    sink_context_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    drop_reason: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    consumed_at: datetime | None = Field(
        default=None, sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True)
    )


# ---------------------------------------------------------------------------
# 11. kaly_control_signals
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
# 12. kaly_thread_events
# ---------------------------------------------------------------------------


class ThreadEvent(SQLModel, table=True):
    """Faithful monotonic per-Thread execution trajectory and control fact stream."""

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
# 13. kaly_thread_checkpoints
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
            "last_folded_event_seq >= 0",
            name="ck_kaly_chk_last_folded_seq_nonneg",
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
    last_folded_event_seq: int = Field(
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
# 14. kaly_tool_effects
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
# 15. kaly_tombstones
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
# 16. kaly_snapshots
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


# ---------------------------------------------------------------------------
# 17. kaly_member_callbacks
# ---------------------------------------------------------------------------


class MemberCallback(SQLModel, table=True):
    """Per-member HTTP webhook callback registration for non-``thread`` actors."""

    __tablename__ = "kaly_member_callbacks"  # type: ignore[assignment]
    __table_args__ = (
        sa.CheckConstraint("actor_kind <> 'thread'", name="ck_kaly_mcb_non_thread"),
        _in_check("mode", MemberCallbackMode, "ck_kaly_mcb_mode"),
    )

    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, primary_key=True, nullable=False),
    )
    actor_kind: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    actor_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    target_url: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    mode: str = Field(
        default="wake",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'wake'")),
    )
    channel_ids: list[str] | None = Field(
        default=None,
        sa_column=sa.Column(ARRAY(sa.Text), nullable=True),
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
# 18. kaly_member_callback_deliveries
# ---------------------------------------------------------------------------


class MemberCallbackDelivery(SQLModel, table=True):
    """Durable zero-delay PG outbox claimed via ``SKIP LOCKED`` by ``MemberCallbackWorker``."""

    __tablename__ = "kaly_member_callback_deliveries"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("trigger", MemberCallbackTrigger, "ck_kaly_mcbd_trigger"),
        _in_check("status", MemberCallbackDeliveryStatus, "ck_kaly_mcbd_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_kaly_mcbd_attempts_nonneg"),
        sa.UniqueConstraint(
            "channel_message_id",
            "actor_kind",
            "actor_id",
            name="uq_kaly_mcbd_msg_actor",
        ),
        sa.Index(
            "ix_kaly_mcbd_claim",
            "next_attempt_at",
            postgresql_where=sa.text("status IN ('pending', 'delivering')"),
        ),
    )

    delivery_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    actor_kind: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    actor_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    channel_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channels.channel_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    channel_message_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_channel_messages.message_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    trigger: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    attempts: int = Field(
        default=0,
        sa_column=sa.Column(sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    next_attempt_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    lease_owner: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
    last_error: str | None = Field(default=None, sa_column=sa.Column(sa.Text, nullable=True))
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


target_metadata = SQLModel.metadata

def serialize_thread_event(event: ThreadEvent) -> dict[str, Any]:
    """Serialize a persisted ``ThreadEvent`` for HTTP pagination and WebSocket streaming."""
    return {
        "event_id": event.event_id,
        "thread_id": event.thread_id,
        "seq": event.seq,
        "turn_id": event.turn_id,
        "causation_message_id": event.causation_message_id,
        "event_type": event.event_type,
        "payload": dict(event.payload_json),
        "created_at": event.created_at.isoformat(),
    }


__all__ = [
    "VALID_CHANNEL_AMBIENT_DELIVERIES",
    "VALID_CHANNEL_DISPATCH_POLICIES",
    "VALID_CHANNEL_MEMBER_ROLES",
    "VALID_CHANNEL_WAKE_PRIORITIES",
    "VALID_CHECKPOINT_LOCALITIES",
    "VALID_CHECKPOINT_STATES",
    "VALID_CONTROL_SIGNAL_KINDS",
    "VALID_HARNESS_TYPES",
    "VALID_MACHINE_ACCESS_MODES",
    "VALID_MACHINE_OWNERSHIP_MODES",
    "VALID_MACHINE_STATUSES",
    "VALID_MEMBER_CALLBACK_DELIVERY_STATUSES",
    "VALID_MEMBER_CALLBACK_MODES",
    "VALID_MEMBER_CALLBACK_TRIGGERS",
    "VALID_MOUNT_PERMISSIONS",
    "VALID_SNAPSHOT_FIDELITIES",
    "VALID_SWITCHBOARD_ENDPOINT_STATUSES",
    "VALID_SWITCHBOARD_ITEM_STATUSES",
    "VALID_SWITCHBOARD_PRIORITIES",
    "VALID_SWITCHBOARD_PROTOCOL_VERSIONS",
    "VALID_SWITCHBOARD_SINK_KINDS",
    "VALID_TOMBSTONE_SCOPE_TYPES",
    "VALID_TOOL_EFFECT_STATUSES",
    "VALID_TOOL_IDEMPOTENCY_CLASSES",
    "WRITABLE_CHANNEL_ROLES",
    "Channel",
    "ChannelAmbientDelivery",
    "ChannelDispatchPolicy",
    "ChannelMember",
    "ChannelMemberRole",
    "ChannelMessage",
    "ChannelStatus",
    "ChannelWakePriority",
    "CheckpointLocality",
    "CheckpointState",
    "ControlSignal",
    "ControlSignalKind",
    "ControlSignalStatus",
    "HarnessType",
    "Machine",
    "MachineAccessMode",
    "MachineOwnershipMode",
    "MachineSnapshot",
    "MachineStatus",
    "MemberCallback",
    "MemberCallbackDelivery",
    "MemberCallbackDeliveryStatus",
    "MemberCallbackMode",
    "MemberCallbackTrigger",
    "MountPermissions",
    "ResourceGroup",
    "ResourceGroupStatus",
    "SnapshotFidelity",
    "SwitchboardEndpoint",
    "SwitchboardEndpointStatus",
    "SwitchboardInboxItem",
    "SwitchboardItemStatus",
    "SwitchboardPriority",
    "SwitchboardProtocolVersion",
    "SwitchboardSinkKind",
    "SwitchboardSource",
    "Thread",
    "ThreadCheckpoint",
    "ThreadEvent",
    "ThreadMachine",
    "ThreadStatus",
    "Tombstone",
    "TombstoneScopeType",
    "ToolEffect",
    "ToolEffectStatus",
    "ToolIdempotencyClass",
    "serialize_thread_event",
    "target_metadata",
]
