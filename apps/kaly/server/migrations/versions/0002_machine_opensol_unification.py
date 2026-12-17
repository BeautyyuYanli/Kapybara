"""Machine + OpenSOL unification schema migration.

Revision ID: 0002_machine_opensol_unification
Revises: 0001_initial_kaly_schema
Create Date: 2026-12-17

Changes:
- ``kaly_machines``:
  - add ``ownership_mode TEXT NOT NULL DEFAULT 'managed'`` with CHECK
    ``ownership_mode IN ('managed', 'attached')``
  - expand ``status`` CHECK constraint to honest 4-state lifecycle
    ``status IN ('active', 'retired', 'destroyed', 'detached')``
  - add non-cascading ``parent_machine_id TEXT NULL`` and ``detached_at TIMESTAMPTZ NULL``
- ``kaly_thread_checkpoints``:
  - add ``last_machine_state_digest TEXT NULL`` for ``<machine_state_update>`` Prompt delta
- ``kaly_snapshots``:
  - add pure logical immutable fork point metadata table decoupled from source Machine lifetime
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_machine_opensol_unification"
down_revision = "0001_initial_kaly_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply Machine + OpenSOL unification columns, constraints, and logical snapshots table."""
    # 1. kaly_machines: ownership_mode, honest 4-state status, parent_machine_id, detached_at.
    op.add_column(
        "kaly_machines",
        sa.Column(
            "ownership_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'managed'"),
        ),
    )
    op.create_check_constraint(
        "ck_kaly_machines_ownership_mode",
        "kaly_machines",
        "ownership_mode IN ('managed', 'attached')",
    )

    op.drop_constraint("ck_kaly_machines_status", "kaly_machines", type_="check")
    op.create_check_constraint(
        "ck_kaly_machines_status",
        "kaly_machines",
        "status IN ('active', 'retired', 'destroyed', 'detached')",
    )

    op.add_column(
        "kaly_machines",
        sa.Column("parent_machine_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "kaly_machines",
        sa.Column("detached_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 2. kaly_thread_checkpoints: last_machine_state_digest.
    op.add_column(
        "kaly_thread_checkpoints",
        sa.Column("last_machine_state_digest", sa.Text(), nullable=True),
    )

    # 3. kaly_snapshots: logical immutable fork points decoupled from source Machine lifetime.
    op.create_table(
        "kaly_snapshots",
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("namespace", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("resource_group_id", sa.Text(), nullable=False),
        sa.Column("source_machine_id", sa.Text(), nullable=True),
        sa.Column("backend_type", sa.Text(), nullable=False),
        sa.Column("snapshot_ref", sa.Text(), nullable=False),
        sa.Column(
            "actual_fidelity",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'filesystem_only'"),
        ),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column(
            "metadata_json",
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
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.CheckConstraint(
            "actual_fidelity IN ('memory_and_fs', 'filesystem_only')",
            name="ck_kaly_snapshots_fidelity",
        ),
    )
    op.create_index(
        "ix_kaly_snapshots_ns_rg",
        "kaly_snapshots",
        ["namespace", "resource_group_id"],
    )
    op.create_index(
        "ix_kaly_snapshots_source",
        "kaly_snapshots",
        ["source_machine_id"],
    )


def downgrade() -> None:
    """Revert Machine + OpenSOL unification schema additions."""
    op.drop_index("ix_kaly_snapshots_source", table_name="kaly_snapshots")
    op.drop_index("ix_kaly_snapshots_ns_rg", table_name="kaly_snapshots")
    op.drop_table("kaly_snapshots")

    op.drop_column("kaly_thread_checkpoints", "last_machine_state_digest")

    op.drop_column("kaly_machines", "detached_at")
    op.drop_column("kaly_machines", "parent_machine_id")

    op.drop_constraint("ck_kaly_machines_status", "kaly_machines", type_="check")
    op.execute(sa.text("UPDATE kaly_machines SET status = 'destroyed' WHERE status = 'detached'"))
    op.create_check_constraint(
        "ck_kaly_machines_status",
        "kaly_machines",
        "status IN ('active', 'retired', 'destroyed')",
    )

    op.drop_constraint("ck_kaly_machines_ownership_mode", "kaly_machines", type_="check")
    op.drop_column("kaly_machines", "ownership_mode")
