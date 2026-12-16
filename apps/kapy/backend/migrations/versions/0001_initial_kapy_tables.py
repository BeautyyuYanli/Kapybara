"""Initial Kapy configuration and thin bookmark tables.

Revision ID: 0001_initial_kapy_tables
Revises: None
Create Date: 2026-12-16 00:00:00+00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_kapy_tables"
down_revision: str | None = None
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Create Kapy's 4 independent tables, keys, constraints, and indexes."""
    op.create_table(
        "kapy_providers",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("base_url", sa.String(length=2048), nullable=True),
        sa.Column("api_key_ref", sa.Text(), nullable=True),
        sa.Column(
            "extra_headers_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_kapy_providers_name", "kapy_providers", ["name"], unique=True)

    op.create_table(
        "kapy_machine_profiles",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("backend", sa.String(length=64), nullable=False),
        sa.Column(
            "config_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "default_spec_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "idle_stop_ttl_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("900"),
        ),
        sa.Column(
            "max_keep_awake_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3600"),
        ),
        sa.Column(
            "transport_dial_mode",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'none'"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_kapy_machine_profiles_name",
        "kapy_machine_profiles",
        ["name"],
        unique=True,
    )

    op.create_table(
        "kapy_agents",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("provider_id", sa.String(length=128), nullable=False),
        sa.Column("model", sa.String(length=255), nullable=False),
        sa.Column(
            "harness",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'pydantic_ai'"),
        ),
        sa.Column("machine_profile_id", sa.String(length=128), nullable=True),
        sa.Column(
            "system_prompt",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "tool_policies_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "mcp_servers_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column("active_snapshot_hash", sa.String(length=80), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["kapy_providers.id"],
            name="fk_kapy_agents_provider_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["machine_profile_id"],
            ["kapy_machine_profiles.id"],
            name="fk_kapy_agents_machine_profile_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_kapy_agents_name", "kapy_agents", ["name"], unique=True)
    op.create_index("ix_kapy_agents_provider_id", "kapy_agents", ["provider_id"], unique=False)
    op.create_index(
        "ix_kapy_agents_machine_profile_id",
        "kapy_agents",
        ["machine_profile_id"],
        unique=False,
    )

    op.create_table(
        "kapy_channel_bookmarks",
        sa.Column("channel_id", sa.String(length=128), nullable=False),
        sa.Column("resource_group_id", sa.String(length=128), nullable=False),
        sa.Column(
            "title",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("channel_id"),
    )
    op.create_index(
        "ix_kapy_channel_bookmarks_resource_group_id",
        "kapy_channel_bookmarks",
        ["resource_group_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop all Kapy tables in reverse dependency order."""
    op.drop_index(
        "ix_kapy_channel_bookmarks_resource_group_id",
        table_name="kapy_channel_bookmarks",
    )
    op.drop_table("kapy_channel_bookmarks")

    op.drop_index("ix_kapy_agents_machine_profile_id", table_name="kapy_agents")
    op.drop_index("ix_kapy_agents_provider_id", table_name="kapy_agents")
    op.drop_index("ix_kapy_agents_name", table_name="kapy_agents")
    op.drop_table("kapy_agents")

    op.drop_index("ix_kapy_machine_profiles_name", table_name="kapy_machine_profiles")
    op.drop_table("kapy_machine_profiles")

    op.drop_index("ix_kapy_providers_name", table_name="kapy_providers")
    op.drop_table("kapy_providers")
