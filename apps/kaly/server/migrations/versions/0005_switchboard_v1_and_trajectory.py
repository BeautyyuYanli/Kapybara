"""Switchboard v1 tables, ChannelMember wake/ambient columns, and trajectory schema alignment.

Revision ID: 0005_switchboard_v1_trajectory
Revises: 0004_member_plane_and_callbacks
Create Date: 2026-12-25

Changes:
- Create the 3 standalone ``Switchboard v1`` tables (18 tables total):
  - ``kaly_switchboard_endpoints`` (backfilled for every existing ``kaly_threads`` row;
    archived threads backfill as ``status='retired'``)
  - ``kaly_switchboard_sources`` (backfilled for active ``thread`` memberships on
    active channels)
  - ``kaly_switchboard_inbox`` (self-contained ``Priority × Timeline`` inbox queue,
    backfilled with any pending ``kaly_inbox_deliveries`` rows in chronological
    ``(created_at, delivery_id)`` order while advancing ``last_inbox_seq`` before
    dropping ``kaly_inbox_deliveries``)
- Extend ``kaly_channel_members`` with ``wake_priority`` (``normal | high``) and
  ``ambient_delivery`` (``context_on_wake | low | none``).
- Rename ``kaly_thread_checkpoints.last_transcript_event_seq`` to
  ``last_folded_event_seq`` (updating its non-negativity check constraint).
- Drop obsolete partial index ``ix_kaly_tev_thread_transcript_seq`` on
  ``kaly_thread_events`` and normalize pre-existing ``transcript_input`` /
  ``transcript_output`` rows to ``input_ingested`` / ``reply_committed``
  (reversing cleanly on downgrade).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Kept <= 32 chars to satisfy PostgreSQL Alembic's default VARCHAR(32) alembic_version.version_num.
revision = "0005_switchboard_v1_trajectory"
down_revision = "0004_member_plane_and_callbacks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply Switchboard v1 (18-table) and trajectory schema alignment."""
    # 1. Create kaly_switchboard_endpoints.
    op.create_table(
        "kaly_switchboard_endpoints",
        sa.Column("endpoint_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("consumer_kind", sa.Text(), nullable=False),
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "protocol_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")
        ),
        sa.Column(
            "last_inbox_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "max_consumed_inbox_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("low_max_defer_seconds", sa.Integer(), nullable=True),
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
        sa.PrimaryKeyConstraint("endpoint_id"),
        sa.ForeignKeyConstraint(
            ["resource_group_id"], ["kaly_resource_groups.resource_group_id"]
        ),
        sa.UniqueConstraint("consumer_kind", "consumer_id", name="uq_kaly_swep_consumer"),
        sa.CheckConstraint("status IN ('active', 'retired')", name="ck_kaly_swep_status"),
        sa.CheckConstraint("protocol_version IN ('v1')", name="ck_kaly_swep_protocol_version"),
        sa.CheckConstraint("last_inbox_seq >= 0", name="ck_kaly_swep_last_inbox_seq_nonneg"),
        sa.CheckConstraint(
            "max_consumed_inbox_seq >= 0", name="ck_kaly_swep_max_consumed_seq_nonneg"
        ),
        sa.CheckConstraint(
            "low_max_defer_seconds IS NULL OR low_max_defer_seconds > 0",
            name="ck_kaly_swep_low_max_defer_pos",
        ),
    )
    op.create_index(
        "ix_kaly_swep_rg_status",
        "kaly_switchboard_endpoints",
        ["resource_group_id", "status"],
    )

    # 2. Create kaly_switchboard_sources.
    op.create_table(
        "kaly_switchboard_sources",
        sa.Column("endpoint_id", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("writable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("coalesce_low", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sink_kind", sa.Text(), nullable=False, server_default=sa.text("'direct'")),
        sa.Column(
            "sink_config_json",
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
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("endpoint_id", "source_id"),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["kaly_switchboard_endpoints.endpoint_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("sink_kind IN ('direct', 'channel')", name="ck_kaly_swsrc_sink_kind"),
    )

    # 3. Create kaly_switchboard_inbox.
    op.create_table(
        "kaly_switchboard_inbox",
        sa.Column("inbox_id", sa.Text(), nullable=False),
        sa.Column("endpoint_id", sa.Text(), nullable=False),
        sa.Column("inbox_seq", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("priority", sa.Text(), nullable=False, server_default=sa.text("'normal'")),
        sa.Column(
            "arrived_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("external_message_id", sa.Text(), nullable=True),
        sa.Column("sender_label", sa.Text(), nullable=True),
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
            "sink_context_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("drop_reason", sa.Text(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("inbox_id"),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["kaly_switchboard_endpoints.endpoint_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("endpoint_id", "inbox_seq", name="uq_kaly_swinb_endpoint_seq"),
        sa.CheckConstraint("inbox_seq > 0", name="ck_kaly_swinb_seq_pos"),
        sa.CheckConstraint(
            "priority IN ('low', 'normal', 'high')", name="ck_kaly_swinb_priority"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'withdrawn', 'dropped')",
            name="ck_kaly_swinb_status",
        ),
    )
    op.create_index(
        "uq_kaly_swinb_endpoint_idem",
        "kaly_switchboard_inbox",
        ["endpoint_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_kaly_swinb_ext_msg",
        "kaly_switchboard_inbox",
        ["endpoint_id", "external_message_id"],
        postgresql_where=sa.text("external_message_id IS NOT NULL"),
    )
    op.create_index(
        "ix_kaly_swinb_pending_src_seq",
        "kaly_switchboard_inbox",
        ["endpoint_id", "source_id", "inbox_seq"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_kaly_swinb_pending_due",
        "kaly_switchboard_inbox",
        ["endpoint_id", "due_at", "inbox_seq"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 4. Backfill Switchboard endpoints, sources, and any pending kaly_inbox_deliveries rows,
    #    then drop obsolete kaly_inbox_deliveries.
    op.execute(
        sa.text(
            "INSERT INTO kaly_switchboard_endpoints ("
            "  endpoint_id, namespace, resource_group_id, consumer_kind, consumer_id,"
            "  status, protocol_version, last_inbox_seq, max_consumed_inbox_seq,"
            "  low_max_defer_seconds, created_at, updated_at, retired_at"
            ") "
            "SELECT "
            "  'thread:' || thread_id, namespace, resource_group_id, 'thread', thread_id,"
            "  CASE WHEN status = 'archived' THEN 'retired' ELSE 'active' END,"
            "  'v1', 0, 0, NULL, created_at, updated_at, archived_at "
            "FROM kaly_threads "
            "ON CONFLICT (endpoint_id) DO NOTHING"
        )
    )
    op.execute(
        sa.text(
            "INSERT INTO kaly_switchboard_sources ("
            "  endpoint_id, source_id, display_name, writable, coalesce_low,"
            "  sink_kind, sink_config_json, created_at, updated_at"
            ") "
            "SELECT "
            "  'thread:' || cm.actor_id,"
            "  'channel:' || cm.channel_id,"
            "  NULL,"
            "  cm.role IN ('member', 'moderator'),"
            "  true,"
            "  'channel',"
            "  jsonb_build_object('channel_id', cm.channel_id),"
            "  cm.created_at,"
            "  cm.updated_at "
            "FROM kaly_channel_members cm "
            "JOIN kaly_channels ch ON ch.channel_id = cm.channel_id "
            "JOIN kaly_threads th ON th.thread_id = cm.actor_id "
            "WHERE cm.actor_kind = 'thread' "
            "  AND ch.status = 'active' "
            "  AND th.status <> 'archived' "
            "ON CONFLICT (endpoint_id, source_id) DO NOTHING"
        )
    )
    op.execute(
        sa.text(
            "WITH pending_ranked AS ("
            "  SELECT "
            "    'inb_' || d.delivery_id AS inbox_id,"
            "    'thread:' || d.target_thread_id AS endpoint_id,"
            "    ROW_NUMBER() OVER ("
            "      PARTITION BY d.target_thread_id "
            "      ORDER BY d.created_at ASC, d.delivery_id ASC"
            "    ) AS inbox_seq,"
            "    'channel:' || m.channel_id AS source_id,"
            "    d.created_at AS arrived_at,"
            "    d.channel_message_id AS external_message_id,"
            "    m.from_kind || ':' || m.from_id AS sender_label,"
            "    m.body_text,"
            "    m.attachments_json,"
            "    jsonb_build_object("
            "      'channel_id', m.channel_id,"
            "      'channel_seq', m.seq,"
            "      'to', to_jsonb(m.to_members)"
            "    ) AS metadata_json,"
            "    jsonb_build_object("
            "      'channel_id', m.channel_id,"
            "      'trigger_message_id', m.message_id,"
            "      'trigger_from_kind', m.from_kind,"
            "      'hop_count', m.hop_count"
            "    ) AS sink_context_json "
            "  FROM kaly_inbox_deliveries d "
            "  JOIN kaly_channel_messages m ON m.message_id = d.channel_message_id "
            "  JOIN kaly_switchboard_endpoints ep "
            "    ON ep.endpoint_id = 'thread:' || d.target_thread_id "
            "  WHERE d.status = 'pending'"
            ") "
            "INSERT INTO kaly_switchboard_inbox ("
            "  inbox_id, endpoint_id, inbox_seq, source_id, priority, arrived_at, due_at,"
            "  status, external_message_id, sender_label, body_text, attachments_json,"
            "  metadata_json, sink_context_json"
            ") "
            "SELECT "
            "  inbox_id, endpoint_id, inbox_seq, source_id, 'normal', arrived_at, arrived_at,"
            "  'pending', external_message_id, sender_label, body_text, attachments_json,"
            "  metadata_json, sink_context_json "
            "FROM pending_ranked"
        )
    )
    op.execute(
        sa.text(
            "UPDATE kaly_switchboard_endpoints ep "
            "SET last_inbox_seq = sub.max_seq "
            "FROM ("
            "  SELECT endpoint_id, MAX(inbox_seq) AS max_seq "
            "  FROM kaly_switchboard_inbox "
            "  GROUP BY endpoint_id"
            ") sub "
            "WHERE ep.endpoint_id = sub.endpoint_id"
        )
    )
    op.drop_index("ix_kaly_inbox_thread_msg", table_name="kaly_inbox_deliveries")
    op.drop_index("ix_kaly_inbox_thread_status_created", table_name="kaly_inbox_deliveries")
    op.drop_table("kaly_inbox_deliveries")

    # 5. Extend kaly_channel_members with wake_priority and ambient_delivery.
    op.add_column(
        "kaly_channel_members",
        sa.Column(
            "wake_priority", sa.Text(), nullable=False, server_default=sa.text("'normal'")
        ),
    )
    op.add_column(
        "kaly_channel_members",
        sa.Column(
            "ambient_delivery",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'context_on_wake'"),
        ),
    )
    op.create_check_constraint(
        "ck_kaly_cm_wake_priority",
        "kaly_channel_members",
        "wake_priority IN ('normal', 'high')",
    )
    op.create_check_constraint(
        "ck_kaly_cm_ambient_delivery",
        "kaly_channel_members",
        "ambient_delivery IN ('context_on_wake', 'low', 'none')",
    )

    # 6. Rename kaly_thread_checkpoints.last_transcript_event_seq -> last_folded_event_seq.
    op.drop_constraint(
        "ck_kaly_chk_last_transcript_nonneg", "kaly_thread_checkpoints", type_="check"
    )
    op.alter_column(
        "kaly_thread_checkpoints",
        "last_transcript_event_seq",
        new_column_name="last_folded_event_seq",
        existing_type=sa.BigInteger(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
    )
    op.create_check_constraint(
        "ck_kaly_chk_last_folded_seq_nonneg",
        "kaly_thread_checkpoints",
        "last_folded_event_seq >= 0",
    )

    # 7. Drop obsolete partial transcript index & normalize event_type names on kaly_thread_events.
    op.drop_index("ix_kaly_tev_thread_transcript_seq", table_name="kaly_thread_events")
    op.execute(
        sa.text(
            "UPDATE kaly_thread_events SET event_type = 'input_ingested' "
            "WHERE event_type = 'transcript_input'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE kaly_thread_events SET event_type = 'reply_committed' "
            "WHERE event_type = 'transcript_output'"
        )
    )


def downgrade() -> None:
    """Revert Switchboard v1 and trajectory schema changes back to 0004.

    Caveat: Downgrade is schema-reversible but **lossy** for Switchboard inbox
    rows — ``kaly_switchboard_inbox`` / ``kaly_switchboard_sources`` /
    ``kaly_switchboard_endpoints`` are dropped and ``kaly_inbox_deliveries`` is
    recreated empty (direct-source items and Switchboard priority metadata have
    no 0004 representation).
    """
    # 7. Restore legacy transcript event_types & partial index on kaly_thread_events.
    op.execute(
        sa.text(
            "UPDATE kaly_thread_events SET event_type = 'transcript_input' "
            "WHERE event_type = 'input_ingested'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE kaly_thread_events SET event_type = 'transcript_output' "
            "WHERE event_type = 'reply_committed'"
        )
    )
    op.create_index(
        "ix_kaly_tev_thread_transcript_seq",
        "kaly_thread_events",
        ["thread_id", "seq"],
        postgresql_where=sa.text("event_type IN ('transcript_input', 'transcript_output')"),
    )

    # 6. Restore kaly_thread_checkpoints.last_transcript_event_seq.
    op.drop_constraint(
        "ck_kaly_chk_last_folded_seq_nonneg", "kaly_thread_checkpoints", type_="check"
    )
    op.alter_column(
        "kaly_thread_checkpoints",
        "last_folded_event_seq",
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

    # 5. Drop wake_priority and ambient_delivery from kaly_channel_members.
    op.drop_constraint("ck_kaly_cm_ambient_delivery", "kaly_channel_members", type_="check")
    op.drop_constraint("ck_kaly_cm_wake_priority", "kaly_channel_members", type_="check")
    op.drop_column("kaly_channel_members", "ambient_delivery")
    op.drop_column("kaly_channel_members", "wake_priority")

    # 3-1. Drop Switchboard v1 tables and recreate empty kaly_inbox_deliveries.
    op.drop_index("ix_kaly_swinb_pending_due", table_name="kaly_switchboard_inbox")
    op.drop_index("ix_kaly_swinb_pending_src_seq", table_name="kaly_switchboard_inbox")
    op.drop_index("ix_kaly_swinb_ext_msg", table_name="kaly_switchboard_inbox")
    op.drop_index("uq_kaly_swinb_endpoint_idem", table_name="kaly_switchboard_inbox")
    op.drop_table("kaly_switchboard_inbox")
    op.drop_table("kaly_switchboard_sources")
    op.drop_index("ix_kaly_swep_rg_status", table_name="kaly_switchboard_endpoints")
    op.drop_table("kaly_switchboard_endpoints")

    # Recreate empty kaly_inbox_deliveries matching 0004 schema (lossy downgrade).
    op.create_table(
        "kaly_inbox_deliveries",
        sa.Column("delivery_id", sa.Text(), nullable=False),
        sa.Column("target_thread_id", sa.Text(), nullable=False),
        sa.Column("channel_message_id", sa.Text(), nullable=False),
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
            ["target_thread_id"], ["kaly_threads.thread_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["channel_message_id"], ["kaly_channel_messages.message_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'withdrawn', 'dropped')",
            name="ck_kaly_inbox_status",
        ),
    )
    op.create_index(
        "ix_kaly_inbox_thread_status_created",
        "kaly_inbox_deliveries",
        ["target_thread_id", "status", "created_at"],
    )
    op.create_index(
        "ix_kaly_inbox_thread_msg",
        "kaly_inbox_deliveries",
        ["target_thread_id", "channel_message_id"],
    )
