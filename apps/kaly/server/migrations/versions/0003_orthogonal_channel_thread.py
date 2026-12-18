"""Orthogonal Channel & Thread M:N model, unified membership, transcript index, approval removal.

Revision ID: 0003_orthogonal_channel_thread
Revises: 0002_machine_opensol_unification
Create Date: 2026-12-18

Changes (clean-slate schema transform):
- Drop ``kaly_pending_actions`` table and its indexes.
- ``kaly_machines``: drop ``allow_cross_group_mount`` (``namespace`` is the sole isolation
  boundary).
- ``kaly_threads``: drop ``channel_id``, ``last_consumed_channel_seq``, ``addressing_mode``,
  and index ``ix_kaly_threads_channel``.
- ``kaly_channel_members``: rebuild with ``thread_id`` FK, narrowed ``role``, ``auto_wake``,
  ``last_consumed_seq``, CHECK constraints (``ck_kaly_cm_role``, ``ck_kaly_cm_thread_fk``,
  ``ck_kaly_cm_auto_wake``, ``ck_kaly_cm_last_consumed_nonneg``), and partial index
  ``ix_kaly_cm_thread``.
- ``kaly_channel_messages``: drop ``message_kind``, ``to_kind``, ``to_id``,
  ``target_message_id``, ``ck_kaly_cmsg_kind``, and ``ix_kaly_cmsg_channel_kind_seq``;
  add ``mentions TEXT[] NOT NULL DEFAULT '{}'`` with GIN index ``ix_kaly_cmsg_mentions``.
- ``kaly_inbox_deliveries``: drop ``delivery_kind``, ``action_id``, ``priority``,
  ``ck_kaly_inbox_delivery_kind``, and ``ix_kaly_inbox_thread_status_prio_created``;
  tighten ``channel_message_id`` to ``NOT NULL``; add ``ix_kaly_inbox_thread_status_created``.
- ``kaly_thread_events``: add partial index ``ix_kaly_tev_thread_transcript_seq``.
- ``kaly_thread_checkpoints``: rename ``last_consumed_channel_seq`` to
  ``last_transcript_event_seq`` and replace CHECK constraint.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_orthogonal_channel_thread"
down_revision = "0002_machine_opensol_unification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply orthogonal Channel <-> Thread M:N schema transformation."""
    # 1. Drop kaly_pending_actions.
    op.drop_index("uq_kaly_pending_actions_active_dedup", table_name="kaly_pending_actions")
    op.drop_index("ix_kaly_pa_thread_tool_hash_status", table_name="kaly_pending_actions")
    op.drop_table("kaly_pending_actions")

    # 2. kaly_machines: drop allow_cross_group_mount.
    op.drop_column("kaly_machines", "allow_cross_group_mount")

    # 3. kaly_threads: drop N:1 channel binding, watermark, and addressing_mode.
    op.drop_index("ix_kaly_threads_channel", table_name="kaly_threads")
    op.drop_constraint("ck_kaly_threads_addressing_mode", "kaly_threads", type_="check")
    op.drop_constraint("ck_kaly_threads_last_consumed_seq_nonneg", "kaly_threads", type_="check")
    op.drop_column("kaly_threads", "channel_id")
    op.drop_column("kaly_threads", "last_consumed_channel_seq")
    op.drop_column("kaly_threads", "addressing_mode")

    # 4. kaly_channel_members: rebuild cleanly with M:N thread FK, auto_wake, and watermark.
    op.drop_index("ix_kaly_cm_actor", table_name="kaly_channel_members")
    op.drop_table("kaly_channel_members")
    op.create_table(
        "kaly_channel_members",
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=False, server_default=sa.text("'member'")),
        sa.Column("auto_wake", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "last_consumed_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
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
        sa.PrimaryKeyConstraint("channel_id", "actor_kind", "actor_id"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["kaly_channels.channel_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["kaly_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "role IN ('member', 'moderator', 'observer')",
            name="ck_kaly_cm_role",
        ),
        # Explicit `thread_id IS NOT NULL` guards against SQL three-valued logic
        # (`thread_id = actor_id` evaluates to UNKNOWN for NULL, which passes CHECK).
        sa.CheckConstraint(
            "(actor_kind = 'thread' AND thread_id IS NOT NULL AND thread_id = actor_id) "
            "OR (actor_kind <> 'thread' AND thread_id IS NULL)",
            name="ck_kaly_cm_thread_fk",
        ),
        sa.CheckConstraint(
            "NOT auto_wake OR (actor_kind = 'thread' AND role IN ('member', 'moderator'))",
            name="ck_kaly_cm_auto_wake",
        ),
        sa.CheckConstraint(
            "last_consumed_seq >= 0",
            name="ck_kaly_cm_last_consumed_nonneg",
        ),
    )
    op.create_index(
        "ix_kaly_cm_thread",
        "kaly_channel_members",
        ["thread_id"],
        postgresql_where=sa.text("thread_id IS NOT NULL"),
    )

    # 5. kaly_channel_messages: pure homogeneous Channel bus + persisted mentions.
    op.drop_index("ix_kaly_cmsg_channel_kind_seq", table_name="kaly_channel_messages")
    op.drop_constraint("ck_kaly_cmsg_kind", "kaly_channel_messages", type_="check")
    op.drop_column("kaly_channel_messages", "message_kind")
    op.drop_column("kaly_channel_messages", "to_kind")
    op.drop_column("kaly_channel_messages", "to_id")
    op.drop_column("kaly_channel_messages", "target_message_id")
    op.add_column(
        "kaly_channel_messages",
        sa.Column(
            "mentions",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.create_index(
        "ix_kaly_cmsg_mentions",
        "kaly_channel_messages",
        ["mentions"],
        postgresql_using="gin",
    )

    # 6. kaly_inbox_deliveries: strictly ChannelMessage pointers, FIFO ordering.
    op.execute(sa.text("DELETE FROM kaly_inbox_deliveries WHERE channel_message_id IS NULL"))
    op.drop_index("ix_kaly_inbox_thread_status_prio_created", table_name="kaly_inbox_deliveries")
    op.drop_constraint("ck_kaly_inbox_delivery_kind", "kaly_inbox_deliveries", type_="check")
    op.drop_column("kaly_inbox_deliveries", "delivery_kind")
    op.drop_column("kaly_inbox_deliveries", "action_id")
    op.drop_column("kaly_inbox_deliveries", "priority")
    op.alter_column(
        "kaly_inbox_deliveries",
        "channel_message_id",
        existing_type=sa.Text(),
        nullable=False,
    )
    op.create_index(
        "ix_kaly_inbox_thread_status_created",
        "kaly_inbox_deliveries",
        ["target_thread_id", "status", "created_at"],
    )

    # 7. kaly_thread_events: partial index for transcript projection.
    op.create_index(
        "ix_kaly_tev_thread_transcript_seq",
        "kaly_thread_events",
        ["thread_id", "seq"],
        postgresql_where=sa.text("event_type IN ('transcript_input', 'transcript_output')"),
    )

    # 8. kaly_thread_checkpoints: rename watermark column.
    op.drop_constraint(
        "ck_kaly_chk_last_consumed_nonneg", "kaly_thread_checkpoints", type_="check"
    )
    op.alter_column(
        "kaly_thread_checkpoints",
        "last_consumed_channel_seq",
        new_column_name="last_transcript_event_seq",
        existing_type=sa.BigInteger(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
    )
    op.create_check_constraint(
        "ck_kaly_chk_last_transcript_nonneg",
        "kaly_thread_checkpoints",
        "last_transcript_event_seq >= 0",
    )


def downgrade() -> None:
    """Revert orthogonal Channel <-> Thread schema transformation back to 0002."""
    # 8. kaly_thread_checkpoints
    op.drop_constraint(
        "ck_kaly_chk_last_transcript_nonneg", "kaly_thread_checkpoints", type_="check"
    )
    op.alter_column(
        "kaly_thread_checkpoints",
        "last_transcript_event_seq",
        new_column_name="last_consumed_channel_seq",
        existing_type=sa.BigInteger(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
    )
    op.create_check_constraint(
        "ck_kaly_chk_last_consumed_nonneg",
        "kaly_thread_checkpoints",
        "last_consumed_channel_seq >= 0",
    )

    # 7. kaly_thread_events
    op.drop_index("ix_kaly_tev_thread_transcript_seq", table_name="kaly_thread_events")

    # 6. kaly_inbox_deliveries
    op.drop_index("ix_kaly_inbox_thread_status_created", table_name="kaly_inbox_deliveries")
    op.alter_column(
        "kaly_inbox_deliveries",
        "channel_message_id",
        existing_type=sa.Text(),
        nullable=True,
    )
    op.add_column(
        "kaly_inbox_deliveries",
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "kaly_inbox_deliveries",
        sa.Column("action_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_inbox_deliveries",
        sa.Column("delivery_kind", sa.Text(), nullable=False, server_default=sa.text("'message'")),
    )
    op.create_check_constraint(
        "ck_kaly_inbox_delivery_kind",
        "kaly_inbox_deliveries",
        "delivery_kind IN ('message', 'execute_approved_action', 'action_denied')",
    )
    op.create_index(
        "ix_kaly_inbox_thread_status_prio_created",
        "kaly_inbox_deliveries",
        ["target_thread_id", "status", "priority", "created_at"],
    )

    # 5. kaly_channel_messages
    op.drop_index("ix_kaly_cmsg_mentions", table_name="kaly_channel_messages")
    op.drop_column("kaly_channel_messages", "mentions")
    op.add_column(
        "kaly_channel_messages",
        sa.Column("target_message_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("to_id", sa.Text(), nullable=False, server_default=sa.text("''")),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("to_kind", sa.Text(), nullable=False, server_default=sa.text("'channel'")),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("message_kind", sa.Text(), nullable=False, server_default=sa.text("'chat'")),
    )
    op.create_check_constraint(
        "ck_kaly_cmsg_kind",
        "kaly_channel_messages",
        "message_kind IN ('chat', 'action_card', 'actor_signal', 'system')",
    )
    op.create_index(
        "ix_kaly_cmsg_channel_kind_seq",
        "kaly_channel_messages",
        ["channel_id", "message_kind", "seq"],
    )

    # 4. kaly_channel_members
    op.drop_index("ix_kaly_cm_thread", table_name="kaly_channel_members")
    op.drop_table("kaly_channel_members")
    op.create_table(
        "kaly_channel_members",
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
            ["channel_id"], ["kaly_channels.channel_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "role IN ('member', 'moderator', 'direct', 'chat_user', 'observer', 'external_sender')",
            name="ck_kaly_cm_role",
        ),
    )
    op.create_index(
        "ix_kaly_cm_actor", "kaly_channel_members", ["actor_kind", "actor_id"]
    )

    # 3. kaly_threads
    op.add_column(
        "kaly_threads",
        sa.Column(
            "addressing_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'strict_addressed'"),
        ),
    )
    op.add_column(
        "kaly_threads",
        sa.Column(
            "last_consumed_channel_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "kaly_threads",
        sa.Column("channel_id", sa.Text(), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE kaly_threads SET channel_id = ("
            "SELECT channel_id FROM kaly_channels "
            "WHERE kaly_channels.resource_group_id = kaly_threads.resource_group_id LIMIT 1)"
        )
    )
    op.alter_column("kaly_threads", "channel_id", existing_type=sa.Text(), nullable=False)
    op.create_foreign_key(
        "kaly_threads_channel_id_fkey",
        "kaly_threads",
        "kaly_channels",
        ["channel_id"],
        ["channel_id"],
    )
    op.create_check_constraint(
        "ck_kaly_threads_addressing_mode",
        "kaly_threads",
        "addressing_mode IN ('strict_addressed', 'implicit_default_recipient')",
    )
    op.create_check_constraint(
        "ck_kaly_threads_last_consumed_seq_nonneg",
        "kaly_threads",
        "last_consumed_channel_seq >= 0",
    )
    op.create_index("ix_kaly_threads_channel", "kaly_threads", ["channel_id"])

    # 2. kaly_machines
    op.add_column(
        "kaly_machines",
        sa.Column(
            "allow_cross_group_mount",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    # 1. kaly_pending_actions
    op.create_table(
        "kaly_pending_actions",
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
            ["thread_id"], ["kaly_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'cancelled', "
            "'executed', 'rejected_by_config_change')",
            name="ck_kaly_pa_status",
        ),
    )
    op.create_index(
        "ix_kaly_pa_thread_tool_hash_status",
        "kaly_pending_actions",
        ["thread_id", "tool_name", "args_hash", "status"],
    )
    op.create_index(
        "uq_kaly_pending_actions_active_dedup",
        "kaly_pending_actions",
        ["thread_id", "tool_name", "args_hash"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
