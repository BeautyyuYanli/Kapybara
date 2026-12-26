"""Create all 6 Kapy v3 product tables (config + host-owned Rooms & Messages).

Revision ID: 0001_kapy_v3_core
Revises:
Create Date: 2026-12-26
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0001_kapy_v3_core"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "kapy_providers",
        sa.Column("id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("base_url", sa.String(length=2048), nullable=True),
        sa.Column("api_key_ref", sa.Text(), nullable=True),
        sa.Column(
            "extra_headers_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kapy_providers_name", "kapy_providers", ["name"], unique=True)

    op.create_table(
        "kapy_machine_profiles",
        sa.Column("id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("backend", sa.String(length=64), nullable=False),
        sa.Column(
            "ownership_mode",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'managed'"),
        ),
        sa.Column(
            "opensol_config_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "default_sandbox_spec_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("opensol_connection_config_json", sa.JSON(), nullable=True),
        sa.Column("opensol_process_manager_config_json", sa.JSON(), nullable=True),
        sa.Column(
            "idle_stop_ttl_seconds", sa.Integer(), nullable=False, server_default=sa.text("900")
        ),
        sa.Column(
            "max_keep_awake_seconds", sa.Integer(), nullable=False, server_default=sa.text("3600")
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_kapy_machine_profiles_name", "kapy_machine_profiles", ["name"], unique=True
    )

    op.create_table(
        "kapy_agents",
        sa.Column("id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column(
            "provider_id",
            sa.String(length=128),
            sa.ForeignKey(
                "kapy_providers.id",
                name="fk_kapy_agents_provider_id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("model", sa.String(length=255), nullable=False),
        sa.Column(
            "machine_profile_id",
            sa.String(length=128),
            sa.ForeignKey(
                "kapy_machine_profiles.id",
                name="fk_kapy_agents_machine_profile_id",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
        sa.Column("system_prompt", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "tool_policies_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("mcp_servers_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("active_snapshot_hash", sa.String(length=80), nullable=False),
        sa.Column(
            "status", sa.String(length=32), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kapy_agents_name", "kapy_agents", ["name"], unique=True)
    op.create_index("ix_kapy_agents_provider_id", "kapy_agents", ["provider_id"])
    op.create_index("ix_kapy_agents_machine_profile_id", "kapy_agents", ["machine_profile_id"])

    op.create_table(
        "kapy_rooms",
        sa.Column("room_id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column(
            "title",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("'Untitled Room'"),
        ),
        sa.Column("resource_group_id", sa.String(length=128), nullable=False),
        sa.Column(
            "status", sa.String(length=32), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column(
            "dispatch_policy",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'targeted'"),
        ),
        sa.Column("default_member_id", sa.String(length=128), nullable=True),
        sa.Column("max_hops", sa.Integer(), nullable=False, server_default=sa.text("4")),
        sa.Column(
            "auto_wake_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_kapy_rooms_resource_group_id", "kapy_rooms", ["resource_group_id"], unique=True
    )

    op.create_table(
        "kapy_room_members",
        sa.Column(
            "room_id",
            sa.String(length=128),
            sa.ForeignKey("kapy_rooms.room_id", name="fk_kapy_rm_room_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("member_id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("member_kind", sa.String(length=32), nullable=False),
        sa.Column(
            "agent_id",
            sa.String(length=128),
            sa.ForeignKey("kapy_agents.id", name="fk_kapy_rm_agent_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("thread_id", sa.String(length=128), nullable=True),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("auto_wake", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kapy_room_members_thread_id", "kapy_room_members", ["thread_id"])

    op.create_table(
        "kapy_room_messages",
        sa.Column("message_id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column(
            "room_id",
            sa.String(length=128),
            sa.ForeignKey("kapy_rooms.room_id", name="fk_kapy_rmsg_room_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kaly_event_id", sa.String(length=128), nullable=True),
        sa.Column("sender_kind", sa.String(length=32), nullable=False),
        sa.Column("sender_id", sa.String(length=128), nullable=False),
        sa.Column("sender_name", sa.String(length=255), nullable=False),
        sa.Column(
            "target_member_ids_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column("reply_to_message_id", sa.String(length=128), nullable=True),
        sa.Column("hop_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("body_text", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "attachments_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("room_id", "seq", name="uq_kapy_room_messages_room_seq"),
        sa.UniqueConstraint("kaly_event_id", name="uq_kapy_room_messages_kaly_event_id"),
    )
    op.create_index(
        "ix_kapy_room_messages_room_created", "kapy_room_messages", ["room_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_kapy_room_messages_room_created", table_name="kapy_room_messages")
    op.drop_table("kapy_room_messages")
    op.drop_index("ix_kapy_room_members_thread_id", table_name="kapy_room_members")
    op.drop_table("kapy_room_members")
    op.drop_index("ix_kapy_rooms_resource_group_id", table_name="kapy_rooms")
    op.drop_table("kapy_rooms")
    op.drop_index("ix_kapy_agents_machine_profile_id", table_name="kapy_agents")
    op.drop_index("ix_kapy_agents_provider_id", table_name="kapy_agents")
    op.drop_index("ix_kapy_agents_name", table_name="kapy_agents")
    op.drop_table("kapy_agents")
    op.drop_index("ix_kapy_machine_profiles_name", table_name="kapy_machine_profiles")
    op.drop_table("kapy_machine_profiles")
    op.drop_index("ix_kapy_providers_name", table_name="kapy_providers")
    op.drop_table("kapy_providers")
