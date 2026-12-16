"""Initial VoltAgent v3 schema for all 14 core voltagent_* PostgreSQL tables.

Revision ID: 0001_initial_voltagent_schema
Revises:
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_initial_voltagent_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create all 14 voltagent_* tables, constraints, partial indexes, and FTS GIN index."""
    # 1. voltagent_resource_groups
    op.create_table(
        "voltagent_resource_groups",
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("auto_wake_credit_limit", sa.Integer(), nullable=True),
        sa.Column("auto_wake_credits", sa.Integer(), nullable=True),
        sa.Column("credit_pool_group_id", sa.Text(), nullable=False),
        sa.Column(
            "auto_wake_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("resource_group_id"),
        sa.CheckConstraint("status IN ('active', 'retired')", name="ck_voltagent_rg_status"),
        sa.CheckConstraint(
            "auto_wake_credit_limit IS NULL OR auto_wake_credit_limit >= 0",
            name="ck_voltagent_rg_credit_limit_nonneg",
        ),
        sa.CheckConstraint(
            "auto_wake_credits IS NULL OR auto_wake_credits >= 0",
            name="ck_voltagent_rg_credits_nonneg",
        ),
    )
    op.create_index(
        "ix_voltagent_rg_namespace_status",
        "voltagent_resource_groups",
        ["namespace", "status"],
    )

    # 2. voltagent_machines
    op.create_table(
        "voltagent_machines",
        sa.Column("machine_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("backend_type", sa.Text(), nullable=False),
        sa.Column("machine_ref", sa.Text(), nullable=False),
        sa.Column("base_snapshot_id", sa.Text(), nullable=True),
        sa.Column(
            "access_mode", sa.Text(), nullable=False, server_default=sa.text("'concurrent'")
        ),
        sa.Column(
            "allow_cross_group_mount",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "last_used_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("awake_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gc_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("gc_last_error", sa.Text(), nullable=True),
        sa.Column("next_gc_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("destroyed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("machine_id"),
        sa.ForeignKeyConstraint(
            ["resource_group_id"], ["voltagent_resource_groups.resource_group_id"]
        ),
        sa.CheckConstraint(
            "access_mode IN ('concurrent', 'exclusive_shell')",
            name="ck_voltagent_machines_access_mode",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'retired', 'destroyed')",
            name="ck_voltagent_machines_status",
        ),
        sa.CheckConstraint("gc_attempts >= 0", name="ck_voltagent_machines_gc_attempts_nonneg"),
    )
    op.create_index(
        "ix_voltagent_machines_rg_status",
        "voltagent_machines",
        ["resource_group_id", "status"],
    )
    op.create_index(
        "ix_voltagent_machines_backend_status_last_used",
        "voltagent_machines",
        ["backend_type", "status", "last_used_at"],
    )
    op.create_index(
        "ix_voltagent_machines_ns_status",
        "voltagent_machines",
        ["namespace", "status"],
    )
    op.create_index(
        "ix_voltagent_machines_retired_gc",
        "voltagent_machines",
        ["next_gc_at"],
        postgresql_where=sa.text("status = 'retired'"),
    )

    # 3. voltagent_channels
    op.create_table(
        "voltagent_channels",
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "dispatch_policy", sa.Text(), nullable=False, server_default=sa.text("'mention_only'")
        ),
        sa.Column("default_responder", sa.Text(), nullable=True),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
        sa.ForeignKeyConstraint(
            ["resource_group_id"], ["voltagent_resource_groups.resource_group_id"]
        ),
        sa.CheckConstraint("status IN ('active', 'archived')", name="ck_voltagent_channels_status"),
        sa.CheckConstraint(
            "dispatch_policy IN ('mention_only', 'moderator', 'broadcast')",
            name="ck_voltagent_channels_dispatch_policy",
        ),
        sa.CheckConstraint("last_seq >= 0", name="ck_voltagent_channels_last_seq_nonneg"),
    )
    op.create_index(
        "ix_voltagent_channels_rg_status",
        "voltagent_channels",
        ["resource_group_id", "status"],
    )
    op.create_index(
        "ix_voltagent_channels_ns_status",
        "voltagent_channels",
        ["namespace", "status"],
    )

    # 4. voltagent_threads
    op.create_table(
        "voltagent_threads",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("profile_id", sa.Text(), nullable=True),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column(
            "last_consumed_channel_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'idle'")),
        sa.Column(
            "has_pending_work", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("wake_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_wake_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "addressing_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'strict_addressed'"),
        ),
        sa.Column("last_config_hash", sa.Text(), nullable=True),
        sa.Column("harness_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("inline_runtime_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("thread_id"),
        sa.ForeignKeyConstraint(
            ["resource_group_id"], ["voltagent_resource_groups.resource_group_id"]
        ),
        sa.ForeignKeyConstraint(["channel_id"], ["voltagent_channels.channel_id"]),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'interrupted', 'archived')",
            name="ck_voltagent_threads_status",
        ),
        sa.CheckConstraint(
            "addressing_mode IN ('strict_addressed', 'implicit_default_recipient')",
            name="ck_voltagent_threads_addressing_mode",
        ),
        sa.CheckConstraint(
            "last_consumed_channel_seq >= 0",
            name="ck_voltagent_threads_last_consumed_seq_nonneg",
        ),
        sa.CheckConstraint("fencing_token >= 0", name="ck_voltagent_threads_fencing_token_nonneg"),
        sa.CheckConstraint("last_seq >= 0", name="ck_voltagent_threads_last_seq_nonneg"),
    )
    op.create_index("ix_voltagent_threads_rg", "voltagent_threads", ["resource_group_id"])
    op.create_index("ix_voltagent_threads_channel", "voltagent_threads", ["channel_id"])
    op.create_index(
        "ix_voltagent_threads_ns_profile", "voltagent_threads", ["namespace", "profile_id"]
    )
    op.create_index(
        "ix_voltagent_threads_pending_wake",
        "voltagent_threads",
        ["wake_requested_at"],
        postgresql_where=sa.text("has_pending_work"),
    )
    op.create_index(
        "ix_voltagent_threads_running_lease",
        "voltagent_threads",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'running'"),
    )

    # 5. voltagent_thread_machines
    op.create_table(
        "voltagent_thread_machines",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("machine_id", sa.Text(), nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "is_execution_host", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("permissions", sa.Text(), nullable=False, server_default=sa.text("'rw'")),
        sa.Column(
            "mounted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("thread_id", "machine_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["machine_id"], ["voltagent_machines.machine_id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("thread_id", "alias", name="uq_voltagent_tm_thread_alias"),
        sa.CheckConstraint("permissions IN ('rw', 'ro')", name="ck_voltagent_tm_permissions"),
        sa.CheckConstraint(
            "NOT is_execution_host OR permissions = 'rw'",
            name="ck_voltagent_tm_exec_host_rw",
        ),
    )
    op.create_index(
        "uq_voltagent_tm_one_exec_host_per_thread",
        "voltagent_thread_machines",
        ["thread_id"],
        unique=True,
        postgresql_where=sa.text("is_execution_host"),
    )
    op.create_index("ix_voltagent_tm_machine", "voltagent_thread_machines", ["machine_id"])

    # 6. voltagent_channel_members
    op.create_table(
        "voltagent_channel_members",
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("channel_id", "actor_kind", "actor_id"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["voltagent_channels.channel_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "role IN ('member', 'moderator', 'direct', 'chat_user', 'observer', 'external_sender')",
            name="ck_voltagent_cm_role",
        ),
    )
    op.create_index(
        "ix_voltagent_cm_actor", "voltagent_channel_members", ["actor_kind", "actor_id"]
    )

    # 7. voltagent_channel_messages
    op.create_table(
        "voltagent_channel_messages",
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("message_kind", sa.Text(), nullable=False),
        sa.Column("from_kind", sa.Text(), nullable=False),
        sa.Column("from_id", sa.Text(), nullable=False),
        sa.Column("from_display_name", sa.Text(), nullable=True),
        sa.Column("to_kind", sa.Text(), nullable=False),
        sa.Column("to_id", sa.Text(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False, server_default=sa.text("'user'")),
        sa.Column("causation_id", sa.Text(), nullable=True),
        sa.Column("correlation_id", sa.Text(), nullable=True),
        sa.Column("target_message_id", sa.Text(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "attachments_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', coalesce(body_text, ''))", persisted=True),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("message_id"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["voltagent_channels.channel_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("seq > 0", name="ck_voltagent_cmsg_seq_pos"),
        sa.CheckConstraint(
            "message_kind IN ('chat', 'action_card', 'actor_signal', 'system')",
            name="ck_voltagent_cmsg_kind",
        ),
        sa.CheckConstraint(
            "origin IN ('user', 'notification', 'automation')",
            name="ck_voltagent_cmsg_origin",
        ),
        sa.UniqueConstraint("channel_id", "seq", name="uq_voltagent_cmsg_channel_seq"),
        sa.UniqueConstraint("idempotency_key", name="uq_voltagent_cmsg_idempotency_key"),
    )
    op.create_index(
        "ix_voltagent_cmsg_search_vector",
        "voltagent_channel_messages",
        ["search_vector"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_voltagent_cmsg_channel_kind_seq",
        "voltagent_channel_messages",
        ["channel_id", "message_kind", "seq"],
    )

    # 8. voltagent_inbox_deliveries
    op.create_table(
        "voltagent_inbox_deliveries",
        sa.Column("delivery_id", sa.Text(), nullable=False),
        sa.Column("target_thread_id", sa.Text(), nullable=False),
        sa.Column("channel_message_id", sa.Text(), nullable=True),
        sa.Column("action_id", sa.Text(), nullable=True),
        sa.Column("delivery_kind", sa.Text(), nullable=False, server_default=sa.text("'message'")),
        sa.Column("input_id", sa.Text(), nullable=True),
        sa.Column("when", sa.Text(), nullable=False, server_default=sa.text("'now'")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("drop_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("delivery_id"),
        sa.ForeignKeyConstraint(
            ["target_thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["channel_message_id"],
            ["voltagent_channel_messages.message_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "delivery_kind IN ('message', 'execute_approved_action', 'action_denied')",
            name="ck_voltagent_inbox_delivery_kind",
        ),
        sa.CheckConstraint(
            "\"when\" IN ('now', 'after_turn', 'when_idle', 'interrupt')",
            name="ck_voltagent_inbox_when",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'withdrawn', 'dropped')",
            name="ck_voltagent_inbox_status",
        ),
    )
    op.create_index(
        "ix_voltagent_inbox_thread_status_prio_created",
        "voltagent_inbox_deliveries",
        ["target_thread_id", "status", "priority", "created_at"],
    )
    op.create_index(
        "ix_voltagent_inbox_thread_input",
        "voltagent_inbox_deliveries",
        ["target_thread_id", "input_id"],
    )

    # 9. voltagent_control_signals
    op.create_table(
        "voltagent_control_signals",
        sa.Column("signal_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column(
            "payload_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("signal_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "kind IN ('cancel', 'compact', 'revocation_check', 'rebuild_context')",
            name="ck_voltagent_ctrl_kind",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'expired')",
            name="ck_voltagent_ctrl_status",
        ),
    )
    op.create_index(
        "ix_voltagent_ctrl_thread_status_created",
        "voltagent_control_signals",
        ["thread_id", "status", "created_at"],
    )

    # 10. voltagent_thread_events
    op.create_table(
        "voltagent_thread_events",
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("turn_id", sa.Text(), nullable=True),
        sa.Column("causation_message_id", sa.Text(), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column(
            "payload_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("event_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("seq > 0", name="ck_voltagent_tev_seq_pos"),
        sa.UniqueConstraint("thread_id", "seq", name="uq_voltagent_tev_thread_seq"),
    )
    op.create_index(
        "ix_voltagent_tev_thread_turn", "voltagent_thread_events", ["thread_id", "turn_id"]
    )

    # 11. voltagent_thread_checkpoints
    op.create_table(
        "voltagent_thread_checkpoints",
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_seq", sa.BigInteger(), nullable=False),
        sa.Column(
            "locality", sa.Text(), nullable=False, server_default=sa.text("'control_plane'")
        ),
        sa.Column(
            "harness_type", sa.Text(), nullable=False, server_default=sa.text("'pydantic_ai'")
        ),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'complete'")),
        sa.Column("config_hash", sa.Text(), nullable=True),
        sa.Column(
            "last_consumed_channel_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("snapshot_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("oar_runtime", sa.Text(), nullable=True),
        sa.Column("harness_session_id", sa.Text(), nullable=True),
        sa.Column("host_machine_id", sa.Text(), nullable=True),
        sa.Column("session_dir", sa.Text(), nullable=True),
        sa.Column("invalidated_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("checkpoint_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["host_machine_id"], ["voltagent_machines.machine_id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint("checkpoint_seq > 0", name="ck_voltagent_chk_seq_pos"),
        sa.CheckConstraint(
            "locality IN ('control_plane', 'machine_local')",
            name="ck_voltagent_chk_locality",
        ),
        sa.CheckConstraint(
            "harness_type IN ('pydantic_ai', 'oar')",
            name="ck_voltagent_chk_harness_type",
        ),
        sa.CheckConstraint(
            "state IN ('complete', 'interrupted', 'invalidated')",
            name="ck_voltagent_chk_state",
        ),
        sa.CheckConstraint(
            "last_consumed_channel_seq >= 0",
            name="ck_voltagent_chk_last_consumed_nonneg",
        ),
        sa.CheckConstraint(
            "(locality = 'control_plane' AND host_machine_id IS NULL) "
            "OR locality = 'machine_local'",
            name="ck_voltagent_chk_locality_host",
        ),
        sa.UniqueConstraint("thread_id", "checkpoint_seq", name="uq_voltagent_chk_thread_seq"),
    )
    op.create_index(
        "ix_voltagent_chk_host_machine", "voltagent_thread_checkpoints", ["host_machine_id"]
    )

    # 12. voltagent_tool_effects
    op.create_table(
        "voltagent_tool_effects",
        sa.Column("effect_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("tool_call_id", sa.Text(), nullable=False),
        sa.Column("turn_id", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column(
            "idempotency_class",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'non_idempotent'"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'started'")),
        sa.Column("result_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("effect_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "idempotency_class IN ('idempotent', 'non_idempotent', 'read_only')",
            name="ck_voltagent_teff_idempotency_class",
        ),
        sa.CheckConstraint(
            "status IN ('started', 'completed', 'failed', 'interrupted')",
            name="ck_voltagent_teff_status",
        ),
        sa.UniqueConstraint("thread_id", "tool_call_id", name="uq_voltagent_teff_thread_call"),
    )
    op.create_index(
        "ix_voltagent_teff_thread_status", "voltagent_tool_effects", ["thread_id", "status"]
    )

    # 13. voltagent_pending_actions
    op.create_table(
        "voltagent_pending_actions",
        sa.Column("action_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("turn_id", sa.Text(), nullable=True),
        sa.Column("tool_call_id", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("args_hash", sa.Text(), nullable=False),
        sa.Column(
            "validated_args",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("override_args", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("answered_by", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("channel_message_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("action_id"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["voltagent_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'cancelled', "
            "'executed', 'rejected_by_config_change')",
            name="ck_voltagent_pa_status",
        ),
    )
    op.create_index(
        "ix_voltagent_pa_thread_tool_hash_status",
        "voltagent_pending_actions",
        ["thread_id", "tool_name", "args_hash", "status"],
    )
    op.create_index(
        "uq_voltagent_pending_actions_active_dedup",
        "voltagent_pending_actions",
        ["thread_id", "tool_name", "args_hash"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 14. voltagent_tombstones
    op.create_table(
        "voltagent_tombstones",
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("scope_type", "scope_id"),
        sa.CheckConstraint(
            "scope_type IN ('namespace', 'resource_group')",
            name="ck_voltagent_tombstones_scope_type",
        ),
    )


def downgrade() -> None:
    """Drop all 14 voltagent_* tables in reverse dependency order."""
    op.drop_table("voltagent_tombstones")
    op.drop_table("voltagent_pending_actions")
    op.drop_table("voltagent_tool_effects")
    op.drop_table("voltagent_thread_checkpoints")
    op.drop_table("voltagent_thread_events")
    op.drop_table("voltagent_control_signals")
    op.drop_table("voltagent_inbox_deliveries")
    op.drop_table("voltagent_channel_messages")
    op.drop_table("voltagent_channel_members")
    op.drop_table("voltagent_thread_machines")
    op.drop_table("voltagent_threads")
    op.drop_table("voltagent_channels")
    op.drop_table("voltagent_machines")
    op.drop_table("voltagent_resource_groups")
