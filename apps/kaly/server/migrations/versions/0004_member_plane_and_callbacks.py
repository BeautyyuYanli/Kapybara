"""Channel Member Plane, structured addressing, and zero-delay member callbacks.

Revision ID: 0004_member_plane_and_callbacks
Revises: 0003_orthogonal_channel_thread
Create Date: 2026-12-18

Changes:
- ``kaly_channels``: switch ``dispatch_policy`` from ``mention_only`` to ``targeted``
  (default ``'targeted'``) and normalize bare ``default_responder`` values to canonical
  ``'thread:<id>'`` form.
- ``kaly_channel_members``: relax ``ck_kaly_cm_auto_wake`` to allow non-``thread`` writable
  members (``NOT auto_wake OR role IN ('member', 'moderator')``) and add composite index
  ``ix_kaly_cm_actor`` on ``(actor_kind, actor_id, channel_id)``.
- ``kaly_channel_messages``: drop ``origin`` (and ``ck_kaly_cmsg_origin``),
  ``causation_id``, ``correlation_id``, and ``mentions`` (and ``ix_kaly_cmsg_mentions``);
  add ``to_members``, ``reply_to``, ``stream_id``, ``hop_count`` (``ck_kaly_cmsg_hop_nonneg``),
  and ``woken_members`` with GIN / partial indexes.
- ``kaly_inbox_deliveries``: drop ``input_id``, ``when`` (and ``ck_kaly_inbox_when``), and
  ``ix_kaly_inbox_thread_input``; add ``ix_kaly_inbox_thread_msg`` on
  ``(target_thread_id, channel_message_id)``.
- Create ``kaly_member_callbacks`` and ``kaly_member_callback_deliveries`` (16 tables total).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_member_plane_and_callbacks"
down_revision = "0003_orthogonal_channel_thread"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply Channel Member Plane, structured addressing, and callback outbox schema."""
    # 1. kaly_channels: 'mention_only' -> 'targeted' and canonical default_responder.
    op.drop_constraint("ck_kaly_channels_dispatch_policy", "kaly_channels", type_="check")
    op.execute(
        sa.text(
            "UPDATE kaly_channels SET dispatch_policy = 'targeted' "
            "WHERE dispatch_policy = 'mention_only'"
        )
    )
    op.alter_column(
        "kaly_channels",
        "dispatch_policy",
        existing_type=sa.Text(),
        server_default=sa.text("'targeted'"),
    )
    op.create_check_constraint(
        "ck_kaly_channels_dispatch_policy",
        "kaly_channels",
        "dispatch_policy IN ('targeted', 'moderator', 'broadcast')",
    )
    op.execute(
        sa.text(
            "UPDATE kaly_channels "
            "SET default_responder = 'thread:' || default_responder "
            "WHERE default_responder IS NOT NULL AND position(':' in default_responder) = 0"
        )
    )

    # 2. kaly_channel_members: allow auto_wake on any writable member + actor lookup index.
    op.drop_constraint("ck_kaly_cm_auto_wake", "kaly_channel_members", type_="check")
    op.create_check_constraint(
        "ck_kaly_cm_auto_wake",
        "kaly_channel_members",
        "NOT auto_wake OR role IN ('member', 'moderator')",
    )
    op.create_index(
        "ix_kaly_cm_actor",
        "kaly_channel_members",
        ["actor_kind", "actor_id", "channel_id"],
    )

    # 3. kaly_channel_messages: structured to_members/reply_to/stream_id/hop_count/woken_members.
    op.drop_index("ix_kaly_cmsg_mentions", table_name="kaly_channel_messages")
    op.drop_constraint("ck_kaly_cmsg_origin", "kaly_channel_messages", type_="check")
    op.drop_column("kaly_channel_messages", "origin")
    op.drop_column("kaly_channel_messages", "causation_id")
    op.drop_column("kaly_channel_messages", "correlation_id")
    op.drop_column("kaly_channel_messages", "mentions")

    op.add_column(
        "kaly_channel_messages",
        sa.Column(
            "to_members",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("reply_to", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("stream_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("hop_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column(
            "woken_members",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.create_check_constraint(
        "ck_kaly_cmsg_hop_nonneg",
        "kaly_channel_messages",
        "hop_count >= 0",
    )
    op.create_index(
        "ix_kaly_cmsg_to",
        "kaly_channel_messages",
        ["to_members"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_kaly_cmsg_channel_reply_to",
        "kaly_channel_messages",
        ["channel_id", "reply_to"],
        postgresql_where=sa.text("reply_to IS NOT NULL"),
    )
    op.create_index(
        "ix_kaly_cmsg_woken_members",
        "kaly_channel_messages",
        ["woken_members"],
        postgresql_using="gin",
    )

    # 4. kaly_inbox_deliveries: drop input_id & when; index by (target_thread_id, message_id).
    op.drop_index("ix_kaly_inbox_thread_input", table_name="kaly_inbox_deliveries")
    op.drop_constraint("ck_kaly_inbox_when", "kaly_inbox_deliveries", type_="check")
    op.drop_column("kaly_inbox_deliveries", "input_id")
    op.drop_column("kaly_inbox_deliveries", "when")
    op.create_index(
        "ix_kaly_inbox_thread_msg",
        "kaly_inbox_deliveries",
        ["target_thread_id", "channel_message_id"],
    )

    # 5. kaly_member_callbacks
    op.create_table(
        "kaly_member_callbacks",
        sa.Column("namespace", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("target_url", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False, server_default=sa.text("'wake'")),
        sa.Column("channel_ids", postgresql.ARRAY(sa.Text()), nullable=True),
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
        sa.PrimaryKeyConstraint("namespace", "actor_kind", "actor_id"),
        sa.CheckConstraint("actor_kind <> 'thread'", name="ck_kaly_mcb_non_thread"),
        sa.CheckConstraint("mode IN ('wake', 'all')", name="ck_kaly_mcb_mode"),
    )

    # 6. kaly_member_callback_deliveries
    op.create_table(
        "kaly_member_callback_deliveries",
        sa.Column("delivery_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("channel_message_id", sa.Text(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("delivery_id"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["kaly_channels.channel_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["channel_message_id"],
            ["kaly_channel_messages.message_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("trigger IN ('wake', 'message')", name="ck_kaly_mcbd_trigger"),
        sa.CheckConstraint(
            "status IN ('pending', 'delivering', 'delivered', 'failed', 'dropped')",
            name="ck_kaly_mcbd_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_kaly_mcbd_attempts_nonneg"),
        sa.UniqueConstraint(
            "channel_message_id",
            "actor_kind",
            "actor_id",
            name="uq_kaly_mcbd_msg_actor",
        ),
    )
    op.create_index(
        "ix_kaly_mcbd_claim",
        "kaly_member_callback_deliveries",
        ["next_attempt_at"],
        postgresql_where=sa.text("status IN ('pending', 'delivering')"),
    )


def downgrade() -> None:
    """Revert Channel Member Plane, structured addressing, and callback tables to 0003."""
    # 6. kaly_member_callback_deliveries
    op.drop_index("ix_kaly_mcbd_claim", table_name="kaly_member_callback_deliveries")
    op.drop_table("kaly_member_callback_deliveries")

    # 5. kaly_member_callbacks
    op.drop_table("kaly_member_callbacks")

    # 4. kaly_inbox_deliveries
    op.drop_index("ix_kaly_inbox_thread_msg", table_name="kaly_inbox_deliveries")
    op.add_column(
        "kaly_inbox_deliveries",
        sa.Column("when", sa.Text(), nullable=False, server_default=sa.text("'now'")),
    )
    op.add_column(
        "kaly_inbox_deliveries",
        sa.Column("input_id", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_kaly_inbox_when",
        "kaly_inbox_deliveries",
        "\"when\" IN ('now', 'after_turn', 'when_idle', 'interrupt')",
    )
    op.create_index(
        "ix_kaly_inbox_thread_input",
        "kaly_inbox_deliveries",
        ["target_thread_id", "input_id"],
    )

    # 3. kaly_channel_messages
    op.drop_index("ix_kaly_cmsg_woken_members", table_name="kaly_channel_messages")
    op.drop_index("ix_kaly_cmsg_channel_reply_to", table_name="kaly_channel_messages")
    op.drop_index("ix_kaly_cmsg_to", table_name="kaly_channel_messages")
    op.drop_constraint("ck_kaly_cmsg_hop_nonneg", "kaly_channel_messages", type_="check")
    op.drop_column("kaly_channel_messages", "woken_members")
    op.drop_column("kaly_channel_messages", "hop_count")
    op.drop_column("kaly_channel_messages", "stream_id")
    op.drop_column("kaly_channel_messages", "reply_to")
    op.drop_column("kaly_channel_messages", "to_members")

    op.add_column(
        "kaly_channel_messages",
        sa.Column(
            "mentions",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("correlation_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("causation_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_channel_messages",
        sa.Column("origin", sa.Text(), nullable=False, server_default=sa.text("'user'")),
    )
    op.create_check_constraint(
        "ck_kaly_cmsg_origin",
        "kaly_channel_messages",
        "origin IN ('user', 'notification', 'automation')",
    )
    op.create_index(
        "ix_kaly_cmsg_mentions",
        "kaly_channel_messages",
        ["mentions"],
        postgresql_using="gin",
    )

    # 2. kaly_channel_members
    op.drop_index("ix_kaly_cm_actor", table_name="kaly_channel_members")
    op.execute(
        sa.text(
            "UPDATE kaly_channel_members SET auto_wake = false "
            "WHERE actor_kind <> 'thread' AND auto_wake = true"
        )
    )
    op.drop_constraint("ck_kaly_cm_auto_wake", "kaly_channel_members", type_="check")
    op.create_check_constraint(
        "ck_kaly_cm_auto_wake",
        "kaly_channel_members",
        "NOT auto_wake OR (actor_kind = 'thread' AND role IN ('member', 'moderator'))",
    )

    # 1. kaly_channels
    op.execute(
        sa.text(
            "UPDATE kaly_channels "
            "SET default_responder = CASE "
            "WHEN default_responder LIKE 'thread:%' THEN substring(default_responder from 8) "
            "WHEN position(':' in default_responder) > 0 THEN NULL "
            "ELSE default_responder END "
            "WHERE default_responder IS NOT NULL"
        )
    )
    op.drop_constraint("ck_kaly_channels_dispatch_policy", "kaly_channels", type_="check")
    op.execute(
        sa.text(
            "UPDATE kaly_channels SET dispatch_policy = 'mention_only' "
            "WHERE dispatch_policy = 'targeted'"
        )
    )
    op.alter_column(
        "kaly_channels",
        "dispatch_policy",
        existing_type=sa.Text(),
        server_default=sa.text("'mention_only'"),
    )
    op.create_check_constraint(
        "ck_kaly_channels_dispatch_policy",
        "kaly_channels",
        "dispatch_policy IN ('mention_only', 'moderator', 'broadcast')",
    )
