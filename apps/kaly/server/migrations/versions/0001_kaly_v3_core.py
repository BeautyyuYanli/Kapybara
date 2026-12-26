"""Initial 13-table Kaly v3 core runtime schema.

Revision ID: 0001_kaly_v3_core
Revises:
Create Date: 2026-12-26 14:55:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0001_kaly_v3_core"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create all 13 authoritative Kaly v3 runtime tables."""
    # 1. kaly_resource_groups
    op.create_table(
        "kaly_resource_groups",
        sa.Column("resource_group_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('active', 'retired')", name="ck_kaly_rg_status"),
    )
    op.create_index("ix_kaly_rg_namespace_status", "kaly_resource_groups", ["namespace", "status"])

    # 2. kaly_machines
    op.create_table(
        "kaly_machines",
        sa.Column("machine_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column(
            "resource_group_id",
            sa.Text(),
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("backend_type", sa.Text(), nullable=False),
        sa.Column("ownership_mode", sa.Text(), nullable=False, server_default=sa.text("'managed'")),
        sa.Column("machine_ref", sa.Text(), nullable=False),
        sa.Column("parent_machine_id", sa.Text(), nullable=True),
        sa.Column("base_snapshot_id", sa.Text(), nullable=True),
        sa.Column("access_mode", sa.Text(), nullable=False, server_default=sa.text("'concurrent'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "capabilities_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "last_used_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("awake_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gc_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_gc_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gc_last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("destroyed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "ownership_mode IN ('managed', 'attached')", name="ck_kaly_machine_ownership_mode"
        ),
        sa.CheckConstraint(
            "access_mode IN ('concurrent', 'exclusive_shell')", name="ck_kaly_machine_access_mode"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'retired', 'destroyed', 'detached')",
            name="ck_kaly_machine_status",
        ),
        sa.CheckConstraint("gc_attempts >= 0", name="ck_kaly_machine_gc_attempts_nonneg"),
    )
    op.create_index("ix_kaly_machines_rg_status", "kaly_machines", ["resource_group_id", "status"])
    op.create_index(
        "ix_kaly_machines_backend_status_used",
        "kaly_machines",
        ["backend_type", "status", "last_used_at"],
    )
    op.create_index("ix_kaly_machines_namespace_status", "kaly_machines", ["namespace", "status"])

    # 3. kaly_snapshots
    op.create_table(
        "kaly_snapshots",
        sa.Column("snapshot_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column(
            "resource_group_id",
            sa.Text(),
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("backend_type", sa.Text(), nullable=False),
        sa.Column("snapshot_ref", sa.Text(), nullable=False),
        sa.Column("actual_fidelity", sa.Text(), nullable=False),
        sa.Column("source_machine_id", sa.Text(), nullable=True),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "actual_fidelity IN ('memory_and_fs', 'filesystem_only')",
            name="ck_kaly_snapshots_fidelity",
        ),
    )
    op.create_index("ix_kaly_snapshots_ns_rg", "kaly_snapshots", ["namespace", "resource_group_id"])
    op.create_index("ix_kaly_snapshots_source", "kaly_snapshots", ["source_machine_id"])

    # 4. kaly_threads
    op.create_table(
        "kaly_threads",
        sa.Column("thread_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column(
            "resource_group_id",
            sa.Text(),
            sa.ForeignKey("kaly_resource_groups.resource_group_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("profile_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'idle'")),
        sa.Column(
            "has_pending_work", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("wake_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_wake_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_config_hash", sa.Text(), nullable=True),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_inbox_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("inline_runtime_config_json", JSONB(), nullable=True),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'interrupted', 'archived')",
            name="ck_kaly_threads_status",
        ),
        sa.CheckConstraint("fencing_token >= 0", name="ck_kaly_threads_fencing_nonneg"),
        sa.CheckConstraint("last_seq >= 0", name="ck_kaly_threads_last_seq_nonneg"),
        sa.CheckConstraint("last_inbox_seq >= 0", name="ck_kaly_threads_last_inbox_seq_nonneg"),
    )
    op.create_index("ix_kaly_threads_rg", "kaly_threads", ["resource_group_id"])
    op.create_index("ix_kaly_threads_ns_profile", "kaly_threads", ["namespace", "profile_id"])
    op.create_index(
        "ix_kaly_threads_pending_wake",
        "kaly_threads",
        ["wake_requested_at"],
        postgresql_where=sa.text("has_pending_work = true"),
    )

    # 5. kaly_thread_machines
    op.create_table(
        "kaly_thread_machines",
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "machine_id",
            sa.Text(),
            sa.ForeignKey("kaly_machines.machine_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("permissions", sa.Text(), nullable=False, server_default=sa.text("'rw'")),
        sa.Column(
            "mounted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("permissions IN ('rw', 'ro')", name="ck_kaly_tm_permissions"),
        sa.UniqueConstraint("thread_id", "alias", name="uq_kaly_tm_thread_alias"),
    )
    op.create_index("ix_kaly_tm_machine_id", "kaly_thread_machines", ["machine_id"])

    # 6. kaly_switchboard_sources
    op.create_table(
        "kaly_switchboard_sources",
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("source_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("writable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # 7. kaly_switchboard_inbox
    op.create_table(
        "kaly_switchboard_inbox",
        sa.Column("inbox_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("inbox_seq", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("priority", sa.Text(), nullable=False, server_default=sa.text("'normal'")),
        sa.Column(
            "arrived_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("external_message_id", sa.Text(), nullable=True),
        sa.Column("sender_label", sa.Text(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "attachments_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("drop_reason", sa.Text(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("priority IN ('low', 'normal', 'high')", name="ck_kaly_swinb_priority"),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'withdrawn', 'dropped')",
            name="ck_kaly_swinb_status",
        ),
        sa.CheckConstraint("inbox_seq > 0", name="ck_kaly_swinb_seq_pos"),
        sa.UniqueConstraint("thread_id", "inbox_seq", name="uq_kaly_swinb_thread_seq"),
    )
    op.create_index(
        "uq_kaly_swinb_thread_idem",
        "kaly_switchboard_inbox",
        ["thread_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_kaly_swinb_pending_src_seq",
        "kaly_switchboard_inbox",
        ["thread_id", "source_id", "inbox_seq"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_kaly_swinb_pending_ext_msg",
        "kaly_switchboard_inbox",
        ["thread_id", "external_message_id"],
        postgresql_where=sa.text("status = 'pending' AND external_message_id IS NOT NULL"),
    )

    # 8. kaly_control_signals
    op.create_table(
        "kaly_control_signals",
        sa.Column("signal_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("payload_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('cancel', 'compact', 'reset_context', 'revocation_check')",
            name="ck_kaly_csig_kind",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'expired')", name="ck_kaly_csig_status"
        ),
    )
    op.create_index(
        "ix_kaly_csig_thread_status_created",
        "kaly_control_signals",
        ["thread_id", "status", "created_at"],
    )

    # 9. kaly_thread_events
    op.create_table(
        "kaly_thread_events",
        sa.Column("event_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("turn_id", sa.Text(), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("seq > 0", name="ck_kaly_tev_seq_pos"),
        sa.UniqueConstraint("thread_id", "seq", name="uq_kaly_tev_thread_seq"),
    )
    op.create_index("ix_kaly_tev_thread_turn", "kaly_thread_events", ["thread_id", "turn_id"])

    # 10. kaly_thread_checkpoints
    op.create_table(
        "kaly_thread_checkpoints",
        sa.Column("checkpoint_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("checkpoint_seq", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'complete'")),
        sa.Column("config_hash", sa.Text(), nullable=True),
        sa.Column(
            "last_folded_event_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("last_machine_state_digest", sa.Text(), nullable=True),
        sa.Column(
            "snapshot_payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "state IN ('complete', 'interrupted', 'invalidated')", name="ck_kaly_tchk_state"
        ),
        sa.CheckConstraint("checkpoint_seq > 0", name="ck_kaly_tchk_seq_pos"),
        sa.CheckConstraint("last_folded_event_seq >= 0", name="ck_kaly_tchk_folded_nonneg"),
        sa.UniqueConstraint("thread_id", "checkpoint_seq", name="uq_kaly_tchk_thread_seq"),
    )

    # 11. kaly_tool_effects
    op.create_table(
        "kaly_tool_effects",
        sa.Column("effect_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_call_id", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column(
            "idempotency_class",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'non_idempotent'"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'started'")),
        sa.Column(
            "result_summary_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "idempotency_class IN ('idempotent', 'non_idempotent', 'read_only')",
            name="ck_kaly_teff_idempotency",
        ),
        sa.CheckConstraint(
            "status IN ('started', 'completed', 'failed', 'interrupted')",
            name="ck_kaly_teff_status",
        ),
        sa.UniqueConstraint("thread_id", "tool_call_id", name="uq_kaly_teff_thread_call"),
    )

    # 12. kaly_outbound_deliveries
    op.create_table(
        "kaly_outbound_deliveries",
        sa.Column("delivery_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column(
            "thread_id",
            sa.Text(),
            sa.ForeignKey("kaly_threads.thread_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'delivering', 'delivered', 'failed', 'dropped')",
            name="ck_kaly_obd_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_kaly_obd_attempts_nonneg"),
        sa.UniqueConstraint("event_id", name="uq_kaly_obd_event_id"),
    )
    op.create_index(
        "ix_kaly_obd_claim",
        "kaly_outbound_deliveries",
        ["next_attempt_at"],
        postgresql_where=sa.text("status IN ('pending', 'delivering')"),
    )
    op.create_index(
        "ix_kaly_obd_ns_rg", "kaly_outbound_deliveries", ["namespace", "resource_group_id"]
    )

    # 13. kaly_tombstones
    op.create_table(
        "kaly_tombstones",
        sa.Column("scope_type", sa.Text(), primary_key=True, nullable=False),
        sa.Column("scope_id", sa.Text(), primary_key=True, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "scope_type IN ('namespace', 'resource_group')",
            name="ck_kaly_tombstones_scope_type",
        ),
    )


def downgrade() -> None:
    """Drop all 13 Kaly v3 runtime tables in reverse dependency order."""
    op.drop_table("kaly_tombstones")
    op.drop_table("kaly_outbound_deliveries")
    op.drop_table("kaly_tool_effects")
    op.drop_table("kaly_thread_checkpoints")
    op.drop_table("kaly_thread_events")
    op.drop_table("kaly_control_signals")
    op.drop_table("kaly_switchboard_inbox")
    op.drop_table("kaly_switchboard_sources")
    op.drop_table("kaly_thread_machines")
    op.drop_table("kaly_threads")
    op.drop_table("kaly_snapshots")
    op.drop_table("kaly_machines")
    op.drop_table("kaly_resource_groups")
