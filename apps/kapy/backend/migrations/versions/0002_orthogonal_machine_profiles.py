"""Upgrade kapy_machine_profiles to three-part orthogonal OpenSOL profile schema.

Revision ID: 0002_orthogonal_machine_profiles
Revises: 0001_initial_kapy_tables
Create Date: 2026-12-17 00:00:00+00:00

In-place data-preserving upgrade (compatible with both PostgreSQL and SQLite):
- Adds ``ownership_mode VARCHAR(32) NOT NULL DEFAULT 'managed'``
- Adds ``opensol_config_json JSON NOT NULL DEFAULT '{}'`` (migrated from ``config_json``)
- Adds ``default_sandbox_spec_json JSON NOT NULL DEFAULT '{}'`` (from ``default_spec_json``)
- Adds ``opensol_connection_config_json JSON NULL``
- Adds ``opensol_process_manager_config_json JSON NULL``
- Adds ``daemon_dial_json JSON NOT NULL DEFAULT '{"mode":"none"}'`` (migrated from
  ``transport_dial_mode`` mapping legacy vendor dial modes onto ``opensol_expose`` /
  ``direct_http``)
- Drops legacy columns ``config_json``, ``default_spec_json``, and ``transport_dial_mode``
"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0002_orthogonal_machine_profiles"
down_revision: str | None = "0001_initial_kapy_tables"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_LEGACY_DIAL_MAP: dict[str, str] = {
    "none": "none",
    "local_uds": "local_uds",
    "docker_net": "opensol_expose",
    "e2b_port": "opensol_expose",
    "openshell_expose": "opensol_expose",
    "opensol_expose": "opensol_expose",
    "k8s_service": "direct_http",
    "direct_http": "direct_http",
    "ssh_forward": "ssh_forward",
}

_LEGACY_KALY_ONLY_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "oar_landlock",
        "control_host",
        "control_tls",
        "exposed_endpoint",
        "forward_local_port",
        "forward_bind_host",
        "sandboxd_config",
        "e2b_access_token",
        "snapshot_ref",
        "control_token",
        "daemon_binary",
        "daemon_args",
        "oar_sessions_root",
        "oar_runner_cmd",
        "files_mode",
        "enable_files",
        "enable_oar",
    }
)


def _migrate_legacy_config_and_dial(
    raw_cfg: dict[str, Any],
    raw_spec: dict[str, Any],
    raw_dial_mode: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    """Strip Kaly-only legacy keys from OpenSOL configs into orthogonal dial/connection fields."""
    cfg = dict(raw_cfg)
    spec = dict(raw_spec)
    spec.pop("snapshot_ref", None)

    dial_mode = _LEGACY_DIAL_MAP.get(str(raw_dial_mode or "none"), "none")
    dial: dict[str, Any] = {"mode": dial_mode}

    exposed_endpoint = cfg.pop("exposed_endpoint", None)
    control_host = cfg.pop("control_host", None)
    control_tls = cfg.pop("control_tls", None)
    forward_local_port = cfg.pop("forward_local_port", None)
    cfg.pop("forward_bind_host", None)
    cfg.pop("oar_landlock", None)
    cfg.pop("snapshot_ref", None)
    cfg.pop("e2b_access_token", None)

    raw_sandboxd = cfg.pop("sandboxd_config", None)
    conn_cfg: dict[str, Any] | None = (
        {"backend": "sandboxd", "config": dict(raw_sandboxd)}
        if isinstance(raw_sandboxd, dict)
        else None
    )

    if isinstance(exposed_endpoint, str) and exposed_endpoint.strip():
        dial["endpoint_template"] = exposed_endpoint.strip()
    elif isinstance(control_host, str) and control_host.strip():
        scheme = "https" if bool(control_tls) else "http"
        host = control_host.strip()
        if host.startswith(("http://", "https://")):
            dial["endpoint_template"] = host
        else:
            dial["endpoint_template"] = f"{scheme}://{host}:{{port}}"

    if isinstance(forward_local_port, int) and not isinstance(forward_local_port, bool):
        if 0 <= forward_local_port <= 65535:
            dial["port"] = forward_local_port

    for dial_key in (
        "control_token",
        "daemon_binary",
        "daemon_args",
        "oar_sessions_root",
        "oar_runner_cmd",
        "files_mode",
        "enable_files",
        "enable_oar",
    ):
        val = cfg.pop(dial_key, None)
        if val is not None:
            dial[dial_key] = val

    # Ensure zero legacy keys linger inside strict OpenSOL BackendConfig input.
    for key in _LEGACY_KALY_ONLY_CONFIG_KEYS:
        cfg.pop(key, None)

    return cfg, spec, conn_cfg, dial


def _normalize_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _require_online_mode() -> None:
    """Fail fast in offline ``--sql`` mode because revision 0002 migrates live rows in-place.

    In online mode, ``migrations/env.py`` disables and restores SQLite
    ``PRAGMA foreign_keys`` outside Alembic's explicit transactional DDL block
    so table rebuilds and ``alembic_version`` updates stay strictly atomic.
    """
    if op.get_context().as_sql:
        raise RuntimeError(
            "Revision 0002_orthogonal_machine_profiles migrates existing JSON payloads "
            "in-place and requires online execution (offline --sql mode is unsupported)."
        )


def upgrade() -> None:
    """Upgrade ``kapy_machine_profiles`` in-place while preserving all existing rows."""
    _require_online_mode()
    with op.batch_alter_table("kapy_machine_profiles") as batch_op:
        batch_op.add_column(
            sa.Column(
                "ownership_mode",
                sa.String(length=32),
                nullable=False,
                server_default=sa.text("'managed'"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "opensol_config_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "default_sandbox_spec_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "opensol_connection_config_json",
                sa.JSON(),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "opensol_process_manager_config_json",
                sa.JSON(),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "daemon_dial_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("""'{"mode":"none"}'"""),
            )
        )

    bind = op.get_bind()
    raw_json_type: sa.types.TypeEngine[Any] = (
        sa.Text() if bind.dialect.name == "sqlite" else sa.JSON()
    )
    read_tbl = sa.table(
        "kapy_machine_profiles",
        sa.column("id", sa.String()),
        sa.column("backend", sa.String()),
        sa.column("config_json", raw_json_type),
        sa.column("default_spec_json", raw_json_type),
        sa.column("transport_dial_mode", sa.String()),
    )
    write_tbl = sa.table(
        "kapy_machine_profiles",
        sa.column("id", sa.String()),
        sa.column("ownership_mode", sa.String()),
        sa.column("opensol_config_json", sa.JSON()),
        sa.column("default_sandbox_spec_json", sa.JSON()),
        sa.column("opensol_connection_config_json", sa.JSON()),
        sa.column("daemon_dial_json", sa.JSON()),
    )

    rows = bind.execute(
        sa.select(
            read_tbl.c.id,
            read_tbl.c.backend,
            read_tbl.c.config_json,
            read_tbl.c.default_spec_json,
            read_tbl.c.transport_dial_mode,
        )
    ).all()

    for row_id, backend, raw_cfg, raw_spec, raw_dial in rows:
        cfg, spec, conn_cfg, dial = _migrate_legacy_config_and_dial(
            _normalize_json_dict(raw_cfg),
            _normalize_json_dict(raw_spec),
            str(raw_dial) if raw_dial is not None else None,
        )
        ownership = "attached" if str(backend or "") == "ssh" else "managed"
        bind.execute(
            write_tbl.update()
            .where(write_tbl.c.id == row_id)
            .values(
                ownership_mode=ownership,
                opensol_config_json=cfg,
                default_sandbox_spec_json=spec,
                opensol_connection_config_json=conn_cfg,
                daemon_dial_json=dial,
            )
        )

    with op.batch_alter_table("kapy_machine_profiles") as batch_op:
        batch_op.drop_column("config_json")
        batch_op.drop_column("default_spec_json")
        batch_op.drop_column("transport_dial_mode")


def downgrade() -> None:
    """Restore legacy ``kapy_machine_profiles`` columns."""
    _require_online_mode()
    with op.batch_alter_table("kapy_machine_profiles") as batch_op:
        batch_op.add_column(
            sa.Column(
                "config_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "default_spec_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "transport_dial_mode",
                sa.String(length=64),
                nullable=False,
                server_default=sa.text("'none'"),
            )
        )

    bind = op.get_bind()
    raw_json_type: sa.types.TypeEngine[Any] = (
        sa.Text() if bind.dialect.name == "sqlite" else sa.JSON()
    )
    read_tbl = sa.table(
        "kapy_machine_profiles",
        sa.column("id", sa.String()),
        sa.column("backend", sa.String()),
        sa.column("opensol_config_json", raw_json_type),
        sa.column("default_sandbox_spec_json", raw_json_type),
        sa.column("daemon_dial_json", raw_json_type),
    )
    write_tbl = sa.table(
        "kapy_machine_profiles",
        sa.column("id", sa.String()),
        sa.column("config_json", sa.JSON()),
        sa.column("default_spec_json", sa.JSON()),
        sa.column("transport_dial_mode", sa.String()),
    )
    rows = bind.execute(
        sa.select(
            read_tbl.c.id,
            read_tbl.c.backend,
            read_tbl.c.opensol_config_json,
            read_tbl.c.default_sandbox_spec_json,
            read_tbl.c.daemon_dial_json,
        )
    ).all()
    for row_id, backend, raw_cfg, raw_spec, raw_dial in rows:
        dial = _normalize_json_dict(raw_dial)
        mode = str(dial.get("mode") or "none")
        backend_str = str(backend or "")
        if mode == "direct_http":
            legacy_mode = (
                "k8s_service" if backend_str in ("agent-sandbox", "k8s") else "direct_http"
            )
        elif mode == "opensol_expose":
            if backend_str == "e2b":
                legacy_mode = "e2b_port"
            elif backend_str == "openshell":
                legacy_mode = "openshell_expose"
            else:
                legacy_mode = "docker_net"
        else:
            legacy_mode = mode
        bind.execute(
            write_tbl.update()
            .where(write_tbl.c.id == row_id)
            .values(
                config_json=_normalize_json_dict(raw_cfg),
                default_spec_json=_normalize_json_dict(raw_spec),
                transport_dial_mode=legacy_mode,
            )
        )

    with op.batch_alter_table("kapy_machine_profiles") as batch_op:
        batch_op.drop_column("daemon_dial_json")
        batch_op.drop_column("opensol_process_manager_config_json")
        batch_op.drop_column("opensol_connection_config_json")
        batch_op.drop_column("default_sandbox_spec_json")
        batch_op.drop_column("opensol_config_json")
        batch_op.drop_column("ownership_mode")
