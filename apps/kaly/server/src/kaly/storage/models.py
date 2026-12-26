"""Authoritative SQLModel definitions for all 13 ``kaly_*`` PostgreSQL tables.

Invariants enforced by this schema (LD-2 / LD-3 / LD-4 / LD-5 / LD-6 / LD-7 / LD-11 / LD-12):
- All timestamps are UTC ``TIMESTAMPTZ`` and all structured blobs are ``JSONB``
  on PostgreSQL.
- Zero plaintext API keys, tokens, or signing secrets are ever stored here.
- ``namespace`` is the sole isolation boundary; ``ResourceGroup`` is strictly a
  flat fate-sharing lifecycle container (zero parent hierarchy, zero credit or
  multi-agent anti-loop columns).
- ``Channel`` and Member Plane are excluded from Kaly core. ``Switchboard`` is
  integrated directly onto ``Thread`` (``kaly_threads`` +
  ``kaly_switchboard_sources`` + ``kaly_switchboard_inbox``).
- ``kaly_thread_events`` is the faithful monotonic per-Thread execution
  trajectory and committed reply ledger; ``kaly_thread_checkpoints`` is a
  disposable ``control_plane``-only ``pydantic-ai`` working-memory cache.
- ``kaly_outbound_deliveries`` backs the PG ``SKIP LOCKED`` durable outbox for
  ``OutboundCallbackWorker`` (delivering ``reply_committed`` and lifecycle
  webhooks with idempotent ``event_id`` keys).
- ``Machine`` stores immutable ``ownership_mode`` (``managed | attached``) and
  honest 4-state logical lifecycle (``active | retired | destroyed | detached``),
  non-cascading provenance (``parent_machine_id``, ``base_snapshot_id``), and
  bounded Layer-1 ``awake_until``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, get_args

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

# ---------------------------------------------------------------------------
# Domain Literal types (single source of truth for CHECK clauses & runtime sets)
# ---------------------------------------------------------------------------

ResourceGroupStatus = Literal["active", "retired"]
MachineAccessMode = Literal["concurrent", "exclusive_shell"]
MachineOwnershipMode = Literal["managed", "attached"]
MachineStatus = Literal["active", "retired", "destroyed", "detached"]
SnapshotFidelity = Literal["memory_and_fs", "filesystem_only"]
ThreadStatus = Literal["idle", "running", "interrupted", "archived"]
MountPermissions = Literal["rw", "ro"]
SwitchboardPriority = Literal["low", "normal", "high"]
SwitchboardItemStatus = Literal["pending", "consumed", "withdrawn", "dropped"]
ControlSignalKind = Literal["cancel", "compact", "reset_context", "revocation_check"]
ControlSignalStatus = Literal["pending", "consumed", "expired"]
CheckpointState = Literal["complete", "interrupted", "invalidated"]
ToolIdempotencyClass = Literal["idempotent", "non_idempotent", "read_only"]
ToolEffectStatus = Literal["started", "completed", "failed", "interrupted"]
OutboundDeliveryStatus = Literal["pending", "delivering", "delivered", "failed", "dropped"]
TombstoneScopeType = Literal["namespace", "resource_group"]


def _literal_set(literal_type: Any) -> frozenset[str]:
    return frozenset(get_args(literal_type))


def _in_check(column_sql: str, literal_type: Any, name: str) -> sa.CheckConstraint:
    quoted = ", ".join(f"'{val}'" for val in get_args(literal_type))
    return sa.CheckConstraint(f"{column_sql} IN ({quoted})", name=name)


VALID_RESOURCE_GROUP_STATUSES: frozenset[str] = _literal_set(ResourceGroupStatus)
VALID_MACHINE_ACCESS_MODES: frozenset[str] = _literal_set(MachineAccessMode)
VALID_MACHINE_OWNERSHIP_MODES: frozenset[str] = _literal_set(MachineOwnershipMode)
VALID_MACHINE_STATUSES: frozenset[str] = _literal_set(MachineStatus)
VALID_SNAPSHOT_FIDELITIES: frozenset[str] = _literal_set(SnapshotFidelity)
VALID_THREAD_STATUSES: frozenset[str] = _literal_set(ThreadStatus)
VALID_MOUNT_PERMISSIONS: frozenset[str] = _literal_set(MountPermissions)
VALID_SWITCHBOARD_PRIORITIES: frozenset[str] = _literal_set(SwitchboardPriority)
VALID_SWITCHBOARD_ITEM_STATUSES: frozenset[str] = _literal_set(SwitchboardItemStatus)
VALID_CONTROL_SIGNAL_KINDS: frozenset[str] = _literal_set(ControlSignalKind)
VALID_CONTROL_SIGNAL_STATUSES: frozenset[str] = _literal_set(ControlSignalStatus)
VALID_CHECKPOINT_STATES: frozenset[str] = _literal_set(CheckpointState)
VALID_TOOL_IDEMPOTENCY_CLASSES: frozenset[str] = _literal_set(ToolIdempotencyClass)
VALID_TOOL_EFFECT_STATUSES: frozenset[str] = _literal_set(ToolEffectStatus)
VALID_OUTBOUND_DELIVERY_STATUSES: frozenset[str] = _literal_set(OutboundDeliveryStatus)
VALID_TOMBSTONE_SCOPE_TYPES: frozenset[str] = _literal_set(TombstoneScopeType)

_JSONB = sa.JSON().with_variant(JSONB(), "postgresql")


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# 1. kaly_resource_groups
# ---------------------------------------------------------------------------


class ResourceGroup(SQLModel, table=True):
    """Flat logical fate-sharing lifecycle reclamation container."""

    __tablename__ = "kaly_resource_groups"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ResourceGroupStatus, "ck_kaly_rg_status"),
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
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    retired_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )


# ---------------------------------------------------------------------------
# 2. kaly_machines
# ---------------------------------------------------------------------------


class Machine(SQLModel, table=True):
    """Logical Tier-1 OpenSOL Machine aggregate owned by a single ResourceGroup."""

    __tablename__ = "kaly_machines"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("ownership_mode", MachineOwnershipMode, "ck_kaly_machine_ownership_mode"),
        _in_check("access_mode", MachineAccessMode, "ck_kaly_machine_access_mode"),
        _in_check("status", MachineStatus, "ck_kaly_machine_status"),
        sa.CheckConstraint("gc_attempts >= 0", name="ck_kaly_machine_gc_attempts_nonneg"),
        sa.Index("ix_kaly_machines_rg_status", "resource_group_id", "status"),
        sa.Index("ix_kaly_machines_backend_status_used", "backend_type", "status", "last_used_at"),
        sa.Index("ix_kaly_machines_namespace_status", "namespace", "status"),
    )

    machine_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    backend_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    ownership_mode: str = Field(
        default="managed",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'managed'")),
    )
    machine_ref: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    parent_machine_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    base_snapshot_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    access_mode: str = Field(
        default="concurrent",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'concurrent'")),
    )
    status: str = Field(
        default="active",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    capabilities_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    last_used_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    awake_until: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    gc_attempts: int = Field(
        default=0,
        sa_column=sa.Column(sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    next_gc_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    gc_last_error: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    retired_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    destroyed_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )


# ---------------------------------------------------------------------------
# 3. kaly_snapshots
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
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    backend_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    snapshot_ref: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    actual_fidelity: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    source_machine_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 4. kaly_threads (with integrated Switchboard mailbox header)
# ---------------------------------------------------------------------------


class Thread(SQLModel, table=True):
    """Standalone persistent single-agent execution identity with integrated Switchboard."""

    __tablename__ = "kaly_threads"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", ThreadStatus, "ck_kaly_threads_status"),
        sa.CheckConstraint("fencing_token >= 0", name="ck_kaly_threads_fencing_nonneg"),
        sa.CheckConstraint("last_seq >= 0", name="ck_kaly_threads_last_seq_nonneg"),
        sa.CheckConstraint("last_inbox_seq >= 0", name="ck_kaly_threads_last_inbox_seq_nonneg"),
        sa.Index("ix_kaly_threads_rg", "resource_group_id"),
        sa.Index("ix_kaly_threads_ns_profile", "namespace", "profile_id"),
        sa.Index(
            "ix_kaly_threads_pending_wake",
            "wake_requested_at",
            postgresql_where=sa.text("has_pending_work = true"),
        ),
    )

    thread_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    profile_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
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
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    next_wake_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    last_config_hash: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    lease_owner: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    lease_expires_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    fencing_token: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    last_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    last_inbox_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    inline_runtime_config_json: dict[str, Any] | None = Field(
        default=None,
        sa_column=sa.Column(_JSONB, nullable=True),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    archived_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )


# ---------------------------------------------------------------------------
# 5. kaly_thread_machines (M:N Machine mount edge)
# ---------------------------------------------------------------------------


class ThreadMachine(SQLModel, table=True):
    """M:N mount edge attaching any active same-namespace Machine to a Thread."""

    __tablename__ = "kaly_thread_machines"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("permissions", MountPermissions, "ck_kaly_tm_permissions"),
        sa.UniqueConstraint("thread_id", "alias", name="uq_kaly_tm_thread_alias"),
        sa.Index("ix_kaly_tm_machine_id", "machine_id"),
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
    permissions: str = Field(
        default="rw",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'rw'")),
    )
    mounted_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 6. kaly_switchboard_sources
# ---------------------------------------------------------------------------


class SwitchboardSource(SQLModel, table=True):
    """Per-Thread ``source_id`` duplex line binding."""

    __tablename__ = "kaly_switchboard_sources"  # type: ignore[assignment]

    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        )
    )
    source_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    display_name: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    writable: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true")),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 7. kaly_switchboard_inbox
# ---------------------------------------------------------------------------


class SwitchboardInboxItem(SQLModel, table=True):
    """Per-Thread prioritized ``source_id``-isolated inbound queue."""

    __tablename__ = "kaly_switchboard_inbox"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("priority", SwitchboardPriority, "ck_kaly_swinb_priority"),
        _in_check("status", SwitchboardItemStatus, "ck_kaly_swinb_status"),
        sa.CheckConstraint("inbox_seq > 0", name="ck_kaly_swinb_seq_pos"),
        sa.UniqueConstraint("thread_id", "inbox_seq", name="uq_kaly_swinb_thread_seq"),
        sa.Index(
            "uq_kaly_swinb_thread_idem",
            "thread_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        ),
        sa.Index(
            "ix_kaly_swinb_pending_src_seq",
            "thread_id",
            "source_id",
            "inbox_seq",
            postgresql_where=sa.text("status = 'pending'"),
        ),
        sa.Index(
            "ix_kaly_swinb_pending_ext_msg",
            "thread_id",
            "external_message_id",
            postgresql_where=sa.text("status = 'pending' AND external_message_id IS NOT NULL"),
        ),
    )

    inbox_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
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
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    status: str = Field(
        default="pending",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'pending'")),
    )
    idempotency_key: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    external_message_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    sender_label: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    body_text: str = Field(
        default="",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("''")),
    )
    attachments_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    drop_reason: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    consumed_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 8. kaly_control_signals
# ---------------------------------------------------------------------------


class ControlSignal(SQLModel, table=True):
    """Cross-process control intents (cancel, compact, reset_context, revocation_check)."""

    __tablename__ = "kaly_control_signals"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("kind", ControlSignalKind, "ck_kaly_csig_kind"),
        _in_check("status", ControlSignalStatus, "ck_kaly_csig_status"),
        sa.Index("ix_kaly_csig_thread_status_created", "thread_id", "status", "created_at"),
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
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    consumed_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )


# ---------------------------------------------------------------------------
# 9. kaly_thread_events
# ---------------------------------------------------------------------------


class ThreadEvent(SQLModel, table=True):
    """Faithful, lossless monotonic per-Thread trajectory & committed reply ledger."""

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
    turn_id: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    event_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    payload_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 10. kaly_thread_checkpoints
# ---------------------------------------------------------------------------


class ThreadCheckpoint(SQLModel, table=True):
    """Disposable ``control_plane``-only ``pydantic-ai`` working-memory cache."""

    __tablename__ = "kaly_thread_checkpoints"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("state", CheckpointState, "ck_kaly_tchk_state"),
        sa.CheckConstraint("checkpoint_seq > 0", name="ck_kaly_tchk_seq_pos"),
        sa.CheckConstraint("last_folded_event_seq >= 0", name="ck_kaly_tchk_folded_nonneg"),
        sa.UniqueConstraint("thread_id", "checkpoint_seq", name="uq_kaly_tchk_thread_seq"),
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
    state: str = Field(
        default="complete",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'complete'")),
    )
    config_hash: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    last_folded_event_seq: int = Field(
        default=0,
        sa_column=sa.Column(sa.BigInteger, nullable=False, server_default=sa.text("0")),
    )
    last_machine_state_digest: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    snapshot_payload: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 11. kaly_tool_effects
# ---------------------------------------------------------------------------


class ToolEffect(SQLModel, table=True):
    """Two-phase tool side-effect ledger guarding crash recovery."""

    __tablename__ = "kaly_tool_effects"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("idempotency_class", ToolIdempotencyClass, "ck_kaly_teff_idempotency"),
        _in_check("status", ToolEffectStatus, "ck_kaly_teff_status"),
        sa.UniqueConstraint("thread_id", "tool_call_id", name="uq_kaly_teff_thread_call"),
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
    tool_name: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    idempotency_class: str = Field(
        default="non_idempotent",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'non_idempotent'")),
    )
    status: str = Field(
        default="started",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'started'")),
    )
    result_summary_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# 12. kaly_outbound_deliveries (Durable PG SKIP LOCKED Outbox, D3-B)
# ---------------------------------------------------------------------------


class OutboundDelivery(SQLModel, table=True):
    """Durable PG ``SKIP LOCKED`` outbox for signed webhook delivery of committed events."""

    __tablename__ = "kaly_outbound_deliveries"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("status", OutboundDeliveryStatus, "ck_kaly_obd_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_kaly_obd_attempts_nonneg"),
        sa.UniqueConstraint("event_id", name="uq_kaly_obd_event_id"),
        sa.Index(
            "ix_kaly_obd_claim",
            "next_attempt_at",
            postgresql_where=sa.text("status IN ('pending', 'delivering')"),
        ),
        sa.Index("ix_kaly_obd_ns_rg", "namespace", "resource_group_id"),
    )

    delivery_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    namespace: str = Field(
        default="default",
        sa_column=sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'")),
    )
    resource_group_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    thread_id: str = Field(
        sa_column=sa.Column(
            sa.Text,
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    event_id: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    event_type: str = Field(sa_column=sa.Column(sa.Text, nullable=False))
    payload_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=sa.Column(_JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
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
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    lease_owner: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    last_error: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    delivered_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )


# ---------------------------------------------------------------------------
# 13. kaly_tombstones
# ---------------------------------------------------------------------------


class Tombstone(SQLModel, table=True):
    """Stage-3 native-dimension (namespace | resource_group) physical purge fence."""

    __tablename__ = "kaly_tombstones"  # type: ignore[assignment]
    __table_args__ = (
        _in_check("scope_type", TombstoneScopeType, "ck_kaly_tombstones_scope_type"),
    )

    scope_type: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    scope_id: str = Field(sa_column=sa.Column(sa.Text, primary_key=True, nullable=False))
    reason: str | None = Field(
        default=None,
        sa_column=sa.Column(sa.Text, nullable=True),
    )
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=sa.Column(
            sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


# ---------------------------------------------------------------------------
# Wire serializers & Alembic target metadata
# ---------------------------------------------------------------------------


def serialize_thread_event(ev: ThreadEvent) -> dict[str, Any]:
    """Serialize one ``ThreadEvent`` into its canonical JSON wire representation."""
    return {
        "event_id": ev.event_id,
        "thread_id": ev.thread_id,
        "seq": ev.seq,
        "turn_id": ev.turn_id,
        "event_type": ev.event_type,
        "payload": dict(ev.payload_json or {}),
        "created_at": ev.created_at.isoformat(),
    }


def serialize_switchboard_source(src: SwitchboardSource) -> dict[str, Any]:
    """Serialize one ``SwitchboardSource`` into its canonical JSON wire representation."""
    return {
        "thread_id": src.thread_id,
        "source_id": src.source_id,
        "display_name": src.display_name,
        "writable": src.writable,
        "metadata": dict(src.metadata_json or {}),
        "created_at": src.created_at.isoformat(),
        "updated_at": src.updated_at.isoformat(),
    }


def serialize_switchboard_inbox_item(item: SwitchboardInboxItem) -> dict[str, Any]:
    """Serialize one ``SwitchboardInboxItem`` into its canonical JSON wire representation."""
    return {
        "inbox_id": item.inbox_id,
        "thread_id": item.thread_id,
        "inbox_seq": item.inbox_seq,
        "source_id": item.source_id,
        "priority": item.priority,
        "arrived_at": item.arrived_at.isoformat(),
        "status": item.status,
        "idempotency_key": item.idempotency_key,
        "external_message_id": item.external_message_id,
        "sender_label": item.sender_label,
        "body_text": item.body_text,
        "attachments": [dict(a) for a in (item.attachments_json or [])],
        "metadata": dict(item.metadata_json or {}),
        "drop_reason": item.drop_reason,
        "consumed_at": item.consumed_at.isoformat() if item.consumed_at else None,
        "created_at": item.created_at.isoformat(),
    }


target_metadata = SQLModel.metadata

__all__ = [
    "VALID_CHECKPOINT_STATES",
    "VALID_CONTROL_SIGNAL_KINDS",
    "VALID_CONTROL_SIGNAL_STATUSES",
    "VALID_MACHINE_ACCESS_MODES",
    "VALID_MACHINE_OWNERSHIP_MODES",
    "VALID_MACHINE_STATUSES",
    "VALID_MOUNT_PERMISSIONS",
    "VALID_OUTBOUND_DELIVERY_STATUSES",
    "VALID_RESOURCE_GROUP_STATUSES",
    "VALID_SNAPSHOT_FIDELITIES",
    "VALID_SWITCHBOARD_ITEM_STATUSES",
    "VALID_SWITCHBOARD_PRIORITIES",
    "VALID_THREAD_STATUSES",
    "VALID_TOMBSTONE_SCOPE_TYPES",
    "VALID_TOOL_EFFECT_STATUSES",
    "VALID_TOOL_IDEMPOTENCY_CLASSES",
    "CheckpointState",
    "ControlSignal",
    "ControlSignalKind",
    "ControlSignalStatus",
    "Machine",
    "MachineAccessMode",
    "MachineOwnershipMode",
    "MachineSnapshot",
    "MachineStatus",
    "MountPermissions",
    "OutboundDelivery",
    "OutboundDeliveryStatus",
    "ResourceGroup",
    "ResourceGroupStatus",
    "SnapshotFidelity",
    "SwitchboardInboxItem",
    "SwitchboardItemStatus",
    "SwitchboardPriority",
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
    "serialize_switchboard_inbox_item",
    "serialize_switchboard_source",
    "serialize_thread_event",
    "target_metadata",
]
