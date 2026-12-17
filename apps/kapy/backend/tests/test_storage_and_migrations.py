"""Storage engine, Alembic migration, deterministic hash, and SecretManager tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from kapy.storage import (
    ConflictError,
    KapyRepository,
    SecretManager,
    SecretResolutionError,
    SecretValidationError,
    compute_agent_snapshot_hash,
    create_async_db_engine,
    create_session_maker,
    normalize_async_database_url,
    normalize_sync_database_url,
    target_metadata,
)

from .conftest import ALEMBIC_INI, run_alembic_upgrade

EXPECTED_TABLES = {
    "kapy_providers",
    "kapy_machine_profiles",
    "kapy_agents",
    "kapy_channel_bookmarks",
}


def test_database_url_normalization() -> None:
    """Verify PostgreSQL and SQLite URL normalization for async runtime and sync Alembic."""
    assert (
        normalize_async_database_url("postgresql://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_async_database_url("postgres://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_async_database_url("postgresql+psycopg://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert normalize_async_database_url("sqlite:///./kapy.sqlite3") == (
        "sqlite+aiosqlite:///./kapy.sqlite3"
    )
    assert normalize_async_database_url("sqlite+aiosqlite:///:memory:") == (
        "sqlite+aiosqlite:///:memory:"
    )

    assert normalize_sync_database_url("sqlite+aiosqlite:///./kapy.sqlite3") == (
        "sqlite:///./kapy.sqlite3"
    )
    assert (
        normalize_sync_database_url("postgresql://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_sync_database_url("postgres://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )


def test_alembic_upgrade_downgrade_upgrade_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real Alembic upgrade -> downgrade -> upgrade when CLI reads KAPY_DATABASE_URL."""
    db_file = tmp_path / "kapy_mig.sqlite3"
    monkeypatch.setenv("KAPY_DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")

    cfg = Config(str(ALEMBIC_INI))
    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        inspector = inspect(sync_engine)
        tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert tables == EXPECTED_TABLES
        assert set(target_metadata.tables.keys()) == EXPECTED_TABLES

        for table_name in EXPECTED_TABLES:
            db_cols = {col["name"] for col in inspector.get_columns(table_name)}
            model_cols = {col.name for col in target_metadata.tables[table_name].columns}
            assert db_cols == model_cols, f"Column mismatch on {table_name}"

        fks = inspector.get_foreign_keys("kapy_agents")
        fk_by_col = {tuple(fk["constrained_columns"]): fk for fk in fks}
        assert fk_by_col[("provider_id",)]["referred_table"] == "kapy_providers"
        assert fk_by_col[("provider_id",)]["options"].get("ondelete") == "RESTRICT"
        assert fk_by_col[("machine_profile_id",)]["referred_table"] == "kapy_machine_profiles"
        assert fk_by_col[("machine_profile_id",)]["options"].get("ondelete") == "SET NULL"
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "base")
    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        remaining = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert remaining == set()
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "head")
    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        recreated = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert recreated == EXPECTED_TABLES
    finally:
        sync_engine.dispose()


def test_alembic_0002_in_place_data_migration_preserves_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify 0001 -> 0002 -> 0001 preserves rows, strips legacy keys, and keeps agent FKs."""
    db_file = tmp_path / "kapy_0002_data.sqlite3"
    monkeypatch.setenv("KAPY_DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")

    cfg = Config(str(ALEMBIC_INI))
    command.upgrade(cfg, "0001_initial_kapy_tables")

    def _as_dict(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            return json.loads(raw)
        raise AssertionError(f"Unexpected JSON value: {raw!r}")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO kapy_providers "
                    "(id, name, kind, extra_headers_json, updated_at) VALUES "
                    "('prov_1', 'openai', 'openai', '{}', '2026-12-16T00:00:00+00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kapy_machine_profiles "
                    "(id, name, backend, config_json, default_spec_json, "
                    "idle_stop_ttl_seconds, max_keep_awake_seconds, "
                    "transport_dial_mode, updated_at) VALUES "
                    "(:id, :name, :backend, :cfg, :spec, :ttl, :ka, :dial, :ts)"
                ),
                [
                    {
                        "id": "mp_none",
                        "name": "local-none",
                        "backend": "local",
                        "cfg": json.dumps(
                            {
                                "root": "/data/none",
                                "oar_landlock": True,
                                "snapshot_ref": "legacy",
                            }
                        ),
                        "spec": json.dumps({"snapshot_ref": "snap_drop", "env": {"A": "1"}}),
                        "ttl": 300,
                        "ka": 900,
                        "dial": "none",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_uds",
                        "name": "local-uds",
                        "backend": "local",
                        "cfg": json.dumps(
                            {
                                "root": "/data/uds",
                                "oar_landlock": False,
                                "daemon_binary": "kapy",
                                "control_token": "tok_uds",
                            }
                        ),
                        "spec": "{}",
                        "ttl": 300,
                        "ka": 900,
                        "dial": "local_uds",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_docker",
                        "name": "docker-old",
                        "backend": "docker",
                        "cfg": json.dumps(
                            {
                                "image": "ubuntu:24.04",
                                "control_host": "127.0.0.1",
                                "control_tls": True,
                                "forward_local_port": 8781,
                                "forward_bind_host": "127.0.0.1",
                                "sandboxd_config": {"endpoint": "http://sd:9000"},
                            }
                        ),
                        "spec": json.dumps({"image": "py:3.12", "snapshot_ref": "old_snap"}),
                        "ttl": 600,
                        "ka": 1800,
                        "dial": "docker_net",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_e2b",
                        "name": "e2b-old",
                        "backend": "e2b",
                        "cfg": json.dumps(
                            {
                                "region": "us",
                                "e2b_access_token": "legacy_tok",
                                "exposed_endpoint": "https://e2b.example/{port}",
                            }
                        ),
                        "spec": json.dumps({"template": "py"}),
                        "ttl": 600,
                        "ka": 1800,
                        "dial": "e2b_port",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_osh",
                        "name": "openshell-old",
                        "backend": "openshell",
                        "cfg": json.dumps({"endpoint": "http://osh:8080"}),
                        "spec": "{}",
                        "ttl": 600,
                        "ka": 1800,
                        "dial": "openshell_expose",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_k8s",
                        "name": "k8s-old",
                        "backend": "agent-sandbox",
                        "cfg": json.dumps({"namespace": "sandboxes", "files_mode": "ro"}),
                        "spec": "{}",
                        "ttl": 600,
                        "ka": 1800,
                        "dial": "k8s_service",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                    {
                        "id": "mp_ssh",
                        "name": "ssh-old",
                        "backend": "ssh",
                        "cfg": json.dumps(
                            {
                                "destination": "u@h",
                                "oar_landlock": True,
                                "forward_local_port": 9090,
                            }
                        ),
                        "spec": "{}",
                        "ttl": 900,
                        "ka": 3600,
                        "dial": "ssh_forward",
                        "ts": "2026-12-16T00:00:00+00:00",
                    },
                ],
            )
            conn.execute(
                text(
                    "INSERT INTO kapy_agents "
                    "(id, name, provider_id, model, harness, machine_profile_id, "
                    "system_prompt, tool_policies_json, mcp_servers_json, "
                    "active_snapshot_hash, status, updated_at) VALUES "
                    "('agt_1', 'coder', 'prov_1', 'gpt-5', 'pydantic_ai', 'mp_docker', "
                    "'hi', '{}', '[]', 'sha256:test', 'active', '2026-12-16T00:00:00+00:00')"
                )
            )
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "head")

    # Verify PRAGMA foreign_key_check is clean on SQLite with foreign_keys=ON & test ORM/API reads!
    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        with sync_engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys = ON"))
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            rows = {
                r[0]: (
                    r[1],
                    _as_dict(r[2]),
                    _as_dict(r[3]),
                    _as_dict(r[4]) if r[4] is not None else None,
                    _as_dict(r[5]),
                )
                for r in conn.execute(
                    text(
                        "SELECT id, ownership_mode, opensol_config_json, "
                        "default_sandbox_spec_json, opensol_connection_config_json, "
                        "daemon_dial_json FROM kapy_machine_profiles"
                    )
                ).all()
            }
            agent_mp = conn.execute(
                text("SELECT machine_profile_id FROM kapy_agents WHERE id = 'agt_1'")
            ).scalar_one()

        assert agent_mp == "mp_docker"
        assert rows["mp_none"] == (
            "managed",
            {"root": "/data/none"},
            {"env": {"A": "1"}},
            None,
            {"mode": "none"},
        )
        assert rows["mp_uds"] == (
            "managed",
            {"root": "/data/uds"},
            {},
            None,
            {"mode": "local_uds", "daemon_binary": "kapy", "control_token": "tok_uds"},
        )
        assert rows["mp_docker"] == (
            "managed",
            {"image": "ubuntu:24.04"},
            {"image": "py:3.12"},
            {"backend": "sandboxd", "config": {"endpoint": "http://sd:9000"}},
            {
                "mode": "opensol_expose",
                "endpoint_template": "https://127.0.0.1:{port}",
                "port": 8781,
            },
        )
        assert rows["mp_e2b"] == (
            "managed",
            {"region": "us"},
            {"template": "py"},
            None,
            {"mode": "opensol_expose", "endpoint_template": "https://e2b.example/{port}"},
        )
        assert rows["mp_osh"] == (
            "managed",
            {"endpoint": "http://osh:8080"},
            {},
            None,
            {"mode": "opensol_expose"},
        )
        assert rows["mp_k8s"] == (
            "managed",
            {"namespace": "sandboxes"},
            {},
            None,
            {"mode": "direct_http", "files_mode": "ro"},
        )
        assert rows["mp_ssh"] == (
            "attached",
            {"destination": "u@h"},
            {},
            None,
            {"mode": "ssh_forward", "port": 9090},
        )
    finally:
        sync_engine.dispose()

    # Post-0002 ORM repository & FastAPI HTTP reads succeed against the migrated database!
    from fastapi.testclient import TestClient

    from kapy.app import create_app
    from kapy.config import KapySettings

    migrated_app = create_app(
        KapySettings(
            database_url=f"sqlite+aiosqlite:///{db_file}",
            auto_create_tables=False,
        )
    )
    with TestClient(migrated_app) as api_client:
        mp_list = api_client.get("/api/machine-profiles")
        assert mp_list.status_code == 200
        by_id = {p["id"]: p for p in mp_list.json()}
        assert by_id["mp_docker"]["opensol_connection_config_json"] == {
            "backend": "sandboxd",
            "config": {"endpoint": "http://sd:9000"},
        }
        assert by_id["mp_ssh"]["ownership_mode"] == "attached"
        ag_list = api_client.get("/api/agents")
        assert ag_list.status_code == 200
        assert ag_list.json()[0]["machine_profile_id"] == "mp_docker"

    # Backend-aware downgrade 0002 -> 0001 preserves rows, dial modes, and kapy_agents FK.
    command.downgrade(cfg, "0001_initial_kapy_tables")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        with sync_engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys = ON"))
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            downgraded = {
                r[0]: (r[1], _as_dict(r[2]), _as_dict(r[3]))
                for r in conn.execute(
                    text(
                        "SELECT id, transport_dial_mode, config_json, default_spec_json "
                        "FROM kapy_machine_profiles"
                    )
                ).all()
            }
            agent_mp_after = conn.execute(
                text("SELECT machine_profile_id FROM kapy_agents WHERE id = 'agt_1'")
            ).scalar_one()

        assert agent_mp_after == "mp_docker"
        assert downgraded["mp_none"][0] == "none"
        assert downgraded["mp_uds"][0] == "local_uds"
        assert downgraded["mp_docker"] == (
            "docker_net",
            {"image": "ubuntu:24.04"},
            {"image": "py:3.12"},
        )
        assert downgraded["mp_e2b"][0] == "e2b_port"
        assert downgraded["mp_osh"][0] == "openshell_expose"
        assert downgraded["mp_k8s"][0] == "k8s_service"
        assert downgraded["mp_ssh"][0] == "ssh_forward"
    finally:
        sync_engine.dispose()


def test_alembic_0002_sqlite_fk_enforced_and_malformed_json_resilience(tmp_path: Path) -> None:
    """P0-3: Real Alembic upgrade/downgrade with PRAGMA foreign_keys=ON preserves FKs & version."""
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from kapy.app import create_app

    from .conftest import make_settings

    db_file = tmp_path / "fk_on.sqlite3"
    db_url = f"sqlite:///{db_file}"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)

    def _enable_fk(dbapi_conn: Any, _rec: Any) -> None:
        if dbapi_conn.__class__.__module__.startswith("sqlite3"):
            dbapi_conn.execute("PRAGMA foreign_keys = ON")

    event.listen(Engine, "connect", _enable_fk)
    try:
        command.upgrade(cfg, "0001_initial_kapy_tables")

        seed_engine = create_engine(db_url)
        try:
            with seed_engine.begin() as conn:
                assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
                conn.execute(
                    text(
                        "INSERT INTO kapy_providers "
                        "(id, name, kind, api_key_ref, extra_headers_json, updated_at) VALUES "
                        "('p1', 'openai', 'openai', 'env://KAPY_TEST_OPENAI_KEY', '{}', "
                        "'2026-12-16T00:00:00+00:00')"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO kapy_machine_profiles "
                        "(id, name, backend, config_json, default_spec_json, "
                        "idle_stop_ttl_seconds, max_keep_awake_seconds, "
                        "transport_dial_mode, updated_at) "
                        "VALUES ('mp_badjson', 'bad', 'docker', '{not-json', '[]', "
                        "600, 1800, 'docker_net', '2026-12-16T00:00:00+00:00')"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO kapy_agents "
                        "(id, name, provider_id, model, harness, machine_profile_id, "
                        "system_prompt, tool_policies_json, mcp_servers_json, "
                        "active_snapshot_hash, status, updated_at) VALUES "
                        "('agt_fk', 'coder', 'p1', 'gpt-5', 'pydantic_ai', 'mp_badjson', "
                        "'hi', '{}', '[]', 'sha256:fk', 'active', '2026-12-16T00:00:00+00:00')"
                    )
                )
        finally:
            seed_engine.dispose()

        # Offline --sql mode fails cleanly because 0002 migrates live JSON rows in-place.
        with pytest.raises(RuntimeError, match="online execution"):
            command.upgrade(cfg, "0001_initial_kapy_tables:head", sql=True)

        # Capture PRAGMA foreign_keys directly on env.py's OWN DBAPI connection right before
        # SQLAlchemy closes it (proving restoration WITHOUT relying on a new-connection listener)
        # AND observe PRAGMA foreign_keys == 0 during DROP TABLE inside the migration!
        fk_during_drop: list[int] = []
        fk_before_close: list[int] = []
        fail_once = {"armed": True}

        def _inject_mid_batch_error(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: Any,
        ) -> None:
            upper = statement.lstrip().upper()
            if upper.startswith("DROP TABLE"):
                raw = _conn.connection.dbapi_connection
                if raw is not None:
                    fk_during_drop.append(int(raw.execute("PRAGMA foreign_keys").fetchone()[0]))
            # Fail right AFTER CREATE TABLE _alembic_tmp_... + INSERT + DROP TABLE
            # kapy_machine_profiles have executed: without transactional DDL this would
            # permanently destroy kapy_machine_profiles and leak _alembic_tmp_...!
            if fail_once["armed"] and "RENAME TO" in upper and "_ALEMBIC_TMP_" in upper:
                fail_once["armed"] = False
                raise RuntimeError("injected_after_alembic_tmp_and_drop_table")

        def _record_fk_on_close(dbapi_conn: Any, _rec: Any) -> None:
            if dbapi_conn.__class__.__module__.startswith("sqlite3"):
                fk_before_close.append(int(dbapi_conn.execute("PRAGMA foreign_keys").fetchone()[0]))

        event.listen(Engine, "before_cursor_execute", _inject_mid_batch_error)
        event.listen(Engine, "close", _record_fk_on_close)
        try:
            # 1. Mid-migration failure after _alembic_tmp_kapy_machine_profiles + DROP TABLE:
            #    transactional DDL MUST roll back atomically (restoring kapy_machine_profiles,
            #    leaving zero _alembic_tmp table) AND restore PRAGMA foreign_keys = 1 on env.py's
            #    own DBAPI connection!
            fk_before_close.clear()
            with pytest.raises(RuntimeError, match="injected_after_alembic_tmp_and_drop_table"):
                command.upgrade(cfg, "head")
            assert fk_during_drop and all(v == 0 for v in fk_during_drop)
            assert fk_before_close and fk_before_close[-1] == 1

            rollback_engine = create_engine(db_url)
            try:
                with rollback_engine.connect() as conn:
                    tables = {
                        r[0]
                        for r in conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type = 'table'")
                        ).fetchall()
                    }
                    assert "kapy_machine_profiles" in tables
                    assert "_alembic_tmp_kapy_machine_profiles" not in tables
                    ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                    assert ver == "0001_initial_kapy_tables"
                    fk_val = conn.execute(
                        text("SELECT machine_profile_id FROM kapy_agents WHERE id = 'agt_fk'")
                    ).scalar_one()
                    assert fk_val == "mp_badjson"
            finally:
                rollback_engine.dispose()

            # 2. Clean retry after rollback succeeds completely via env.py with PRAGMA FK restored!
            fk_during_drop.clear()
            fk_before_close.clear()
            command.upgrade(cfg, "head")
            assert fk_during_drop and all(v == 0 for v in fk_during_drop)
            assert fk_before_close and fk_before_close[-1] == 1
        finally:
            event.remove(Engine, "before_cursor_execute", _inject_mid_batch_error)
            event.remove(Engine, "close", _record_fk_on_close)

        # Verify on a brand-new connection that alembic_version AND kapy_agents FK survived!
        check_engine = create_engine(db_url)
        try:
            with check_engine.connect() as conn:
                assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
                assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
                ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert ver == "0002_orthogonal_machine_profiles"
                fk_val = conn.execute(
                    text("SELECT machine_profile_id FROM kapy_agents WHERE id = 'agt_fk'")
                ).scalar_one()
                assert fk_val == "mp_badjson"
                row = conn.execute(
                    text(
                        "SELECT opensol_config_json, default_sandbox_spec_json, daemon_dial_json "
                        "FROM kapy_machine_profiles WHERE id = 'mp_badjson'"
                    )
                ).one()

                def _parse_json(raw: Any) -> dict[str, Any]:
                    return raw if isinstance(raw, dict) else json.loads(raw)

                assert _parse_json(row[0]) == {}
                assert _parse_json(row[1]) == {}
                assert _parse_json(row[2]) == {"mode": "opensol_expose"}
        finally:
            check_engine.dispose()

        # Verify migrated 0001 -> 0002 profile projects via /internal/kaly/wake-admission!
        import os

        prev_key = os.environ.get("KAPY_TEST_OPENAI_KEY")
        os.environ["KAPY_TEST_OPENAI_KEY"] = "sk-migrated-test"
        try:
            settings = make_settings(f"sqlite+aiosqlite:///{db_file}", internal_token="tok-mig-adm")
            app = create_app(settings)
            with TestClient(app) as client:
                r_adm = client.post(
                    "/internal/kaly/wake-admission",
                    json={
                        "resource_group_id": "rg_mig",
                        "thread_id": "th_mig",
                        "profile_id": "agt_fk",
                    },
                    headers={"X-Kapy-Internal-Token": "tok-mig-adm"},
                )
                assert r_adm.status_code == 200, r_adm.text
                adm_body = r_adm.json()
                assert adm_body["config_hash"] == "sha256:fk"
                mp_proj = adm_body["runtime_config"]["machine_profile"]
                assert mp_proj["profile_id"] == "mp_badjson"
                assert mp_proj["backend"] == "docker"
                assert mp_proj["ownership_mode"] == "managed"
                assert mp_proj["opensol_config"] == {}
                assert mp_proj["default_sandbox_spec"] == {}
                assert mp_proj["daemon_dial"]["mode"] == "opensol_expose"
        finally:
            if prev_key is None:
                os.environ.pop("KAPY_TEST_OPENAI_KEY", None)
            else:
                os.environ["KAPY_TEST_OPENAI_KEY"] = prev_key

        # Run REAL alembic.command.downgrade back to 0001 with PRAGMA foreign_keys=ON!
        command.downgrade(cfg, "0001_initial_kapy_tables")

        down_engine = create_engine(db_url)
        try:
            with down_engine.connect() as conn:
                assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
                assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
                ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert ver == "0001_initial_kapy_tables"
                fk_val = conn.execute(
                    text("SELECT machine_profile_id FROM kapy_agents WHERE id = 'agt_fk'")
                ).scalar_one()
                assert fk_val == "mp_badjson"
        finally:
            down_engine.dispose()
    finally:
        event.remove(Engine, "connect", _enable_fk)


def test_alembic_programmatic_sqlalchemy_url_overrides_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit Alembic sqlalchemy.url must take precedence over ambient KAPY_DATABASE_URL."""
    monkeypatch.setenv(
        "KAPY_DATABASE_URL",
        "sqlite+aiosqlite:////nonexistent_probe/should_not_be_used.sqlite3",
    )
    target_db = tmp_path / "programmatic.sqlite3"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{target_db}")

    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{target_db}")
    try:
        tables = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert tables == EXPECTED_TABLES
    finally:
        sync_engine.dispose()


async def test_sqlite_enforces_foreign_keys_and_repository_recomputes_hash(tmp_path: Path) -> None:
    """Verify PRAGMA foreign_keys=ON, RESTRICT on provider, and hash refresh on profile delete."""
    db_url = run_alembic_upgrade(tmp_path / "fk_test.sqlite3")
    engine = create_async_db_engine(db_url)
    session_maker = create_session_maker(engine)
    repo = KapyRepository(session_maker, SecretManager("enc-key"))

    try:
        async with session_maker() as session:
            fk_enabled = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            assert fk_enabled == 1

        provider = await repo.create_provider(name="openai-main", kind="openai", api_key_ref="sk-1")
        profile = await repo.create_machine_profile(name="docker-dev", backend="docker")
        agent = await repo.create_agent(
            name="coder",
            provider_id=provider.id,
            model="gpt-5",
            machine_profile_id=profile.id,
            system_prompt="Be precise.",
            tool_policies_json={"b": 2, "a": 1},
            mcp_servers_json=[{"id": "srv1", "url": "http://mcp.local"}],
        )

        # Direct SQL delete of referenced provider must fail at DB FK level (RESTRICT).
        async with session_maker() as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text("DELETE FROM kapy_providers WHERE id = :pid"),
                    {"pid": provider.id},
                )
                await session.commit()
            await session.rollback()

        # Repository delete relies on DB RESTRICT and maps IntegrityError to ConflictError.
        with pytest.raises(ConflictError):
            await repo.delete_provider(provider.id)

        old_hash = agent.active_snapshot_hash
        assert old_hash.startswith("sha256:")
        assert len(old_hash) == len("sha256:") + 64

        # Deleting machine profile clears agent.machine_profile_id and refreshes hash.
        await repo.delete_machine_profile(profile.id)
        updated_agent = await repo.get_agent(agent.id)
        assert updated_agent is not None
        assert updated_agent.machine_profile_id is None
        assert updated_agent.active_snapshot_hash != old_hash
        assert updated_agent.active_snapshot_hash == compute_agent_snapshot_hash(
            provider_id=provider.id,
            model="gpt-5",
            harness="pydantic_ai",
            machine_profile_id=None,
            system_prompt="Be precise.",
            tool_policies_json={"a": 1, "b": 2},
            mcp_servers_json=[{"url": "http://mcp.local", "id": "srv1"}],
        )
        assert updated_agent.updated_at.tzinfo is not None
    finally:
        await engine.dispose()


async def test_concurrent_upsert_bookmark_handles_integrity_race(tmp_path: Path) -> None:
    """Verify 10 concurrent upsert_bookmark calls on the same channel_id never fail."""
    db_url = run_alembic_upgrade(tmp_path / "upsert_race.sqlite3")
    engine = create_async_db_engine(db_url)
    session_maker = create_session_maker(engine)
    repo = KapyRepository(session_maker, SecretManager(None))

    try:
        results = await asyncio.gather(
            *[
                repo.upsert_bookmark(
                    channel_id="ch_concurrent",
                    resource_group_id="rg_1",
                    title="Initial Title",
                    preserve_existing_title=True,
                )
                for _ in range(10)
            ]
        )
        assert len(results) == 10
        assert all(row.channel_id == "ch_concurrent" for row in results)

        stored = await repo.get_bookmark("ch_concurrent")
        assert stored is not None
        assert stored.title == "Initial Title"

        # preserve_existing_title=True leaves title untouched; False overwrites it.
        await repo.upsert_bookmark(
            channel_id="ch_concurrent",
            resource_group_id="rg_1",
            title="Should Not Overwrite",
            preserve_existing_title=True,
        )
        kept = await repo.get_bookmark("ch_concurrent")
        assert kept is not None and kept.title == "Initial Title"

        await repo.upsert_bookmark(
            channel_id="ch_concurrent",
            resource_group_id="rg_1",
            title="Explicit New Title",
            preserve_existing_title=False,
        )
        replaced = await repo.get_bookmark("ch_concurrent")
        assert replaced is not None and replaced.title == "Explicit New Title"
    finally:
        await engine.dispose()


_BASE_SNAPSHOT_KWARGS: dict[str, Any] = {
    "provider_id": "prov_1",
    "model": "claude-sonnet",
    "harness": "pydantic_ai",
    "machine_profile_id": "mp_1",
    "system_prompt": "Hello 世界",
    "tool_policies_json": {"a": {"x": 2, "y": 1}, "z": True},
    "mcp_servers_json": [{"id": "m1", "url": "http://s"}],
}


def test_deterministic_snapshot_hash_golden_digest_and_key_order() -> None:
    """Verify canonical UTF-8 golden digest and independence from dict key order."""
    canonical_bytes = (
        '{"harness":"pydantic_ai","machine_profile_id":"mp_1",'
        '"mcp_servers":[{"id":"m1","url":"http://s"}],'
        '"model":"claude-sonnet","provider_id":"prov_1",'
        '"system_prompt":"Hello 世界","tool_policies":{"a":{"x":2,"y":1},"z":true}}'
    ).encode()
    expected_golden = f"sha256:{hashlib.sha256(canonical_bytes).hexdigest()}"

    hash_a = compute_agent_snapshot_hash(**_BASE_SNAPSHOT_KWARGS)
    hash_b = compute_agent_snapshot_hash(
        provider_id="prov_1",
        model="claude-sonnet",
        harness="pydantic_ai",
        machine_profile_id="mp_1",
        system_prompt="Hello 世界",
        tool_policies_json={"z": True, "a": {"y": 1, "x": 2}},
        mcp_servers_json=[{"url": "http://s", "id": "m1"}],
    )
    assert hash_a == expected_golden
    assert hash_b == expected_golden


@pytest.mark.parametrize(
    ("field_name", "mutated_value"),
    [
        ("provider_id", "prov_2"),
        ("model", "gpt-5"),
        ("harness", "oar"),
        ("machine_profile_id", None),
        ("system_prompt", "Different prompt"),
        ("tool_policies_json", {"a": {"x": 9, "y": 1}, "z": True}),
        ("mcp_servers_json", [{"id": "m2", "url": "http://other"}]),
    ],
)
def test_snapshot_hash_sensitive_to_every_execution_field(
    field_name: str, mutated_value: Any
) -> None:
    """Mutating any one of the 7 execution fields must produce a distinct snapshot hash."""
    baseline = compute_agent_snapshot_hash(**_BASE_SNAPSHOT_KWARGS)
    mutated = dict(_BASE_SNAPSHOT_KWARGS)
    mutated[field_name] = mutated_value
    assert compute_agent_snapshot_hash(**mutated) != baseline


def test_secret_manager_protect_redact_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify env://, file://, Fernet enc:v1:, plain:, redaction, and failure modes."""
    passphrase = "my-strong-passphrase"
    enc_mgr = SecretManager(passphrase)
    fresh_enc_mgr = SecretManager(passphrase)
    plain_mgr = SecretManager(None)
    wrong_key_mgr = SecretManager("different-passphrase")

    # Empty / None
    assert enc_mgr.protect(None) is None
    assert enc_mgr.protect("") is None
    assert enc_mgr.redact(None) == (None, False)
    assert enc_mgr.resolve(None) is None

    # Reserved prefixes and malformed references rejected from callers (including trailing newline)
    for invalid_ref in (
        "enc:v1:forged",
        "plain:forged",
        "env://",
        "env://BAD NAME",
        "env://OPENAI_API_KEY\n",
        "file://",
        "file://   ",
    ):
        with pytest.raises(SecretValidationError):
            enc_mgr.protect(invalid_ref)

    # env:// reference
    stored_env = enc_mgr.protect("env://KAPY_TEST_API_KEY")
    assert stored_env == "env://KAPY_TEST_API_KEY"
    assert enc_mgr.redact(stored_env) == ("env://KAPY_TEST_API_KEY", True)
    monkeypatch.delenv("KAPY_TEST_API_KEY", raising=False)
    with pytest.raises(SecretResolutionError, match="not set or empty"):
        enc_mgr.resolve(stored_env)
    monkeypatch.setenv("KAPY_TEST_API_KEY", "sk-from-env")
    assert enc_mgr.resolve(stored_env) == "sk-from-env"

    # file:// reference (trims trailing \r\n)
    key_file = tmp_path / "provider.key"
    key_file.write_text("sk-from-file\r\n", encoding="utf-8")
    stored_file = enc_mgr.protect(f"file://{key_file}")
    assert stored_file == f"file://{key_file}"
    assert enc_mgr.redact(stored_file) == (f"file://{key_file}", True)
    assert enc_mgr.resolve(stored_file) == "sk-from-file"

    missing_file_ref = enc_mgr.protect(f"file://{tmp_path / 'missing.key'}")
    with pytest.raises(SecretResolutionError, match="Failed to read secret file"):
        enc_mgr.resolve(missing_file_ref)

    empty_file = tmp_path / "empty.key"
    empty_file.write_text("\r\n", encoding="utf-8")
    with pytest.raises(SecretResolutionError, match="is empty"):
        enc_mgr.resolve(f"file://{empty_file}")

    # Fernet encrypted raw API key verified with fresh SecretManager AND independent Fernet
    stored_enc = enc_mgr.protect("sk-live-super-secret")
    assert stored_enc is not None
    assert stored_enc.startswith("enc:v1:")
    assert "sk-live-super-secret" not in stored_enc
    assert enc_mgr.redact(stored_enc) == ("enc:v1:****", True)
    assert fresh_enc_mgr.resolve(stored_enc) == "sk-live-super-secret"

    independent_key = base64.urlsafe_b64encode(hashlib.sha256(passphrase.encode("utf-8")).digest())
    decrypted = Fernet(independent_key).decrypt(stored_enc[len("enc:v1:") :].encode("ascii"))
    assert decrypted.decode("utf-8") == "sk-live-super-secret"

    with pytest.raises(SecretResolutionError, match="Failed to decrypt"):
        wrong_key_mgr.resolve(stored_enc)
    with pytest.raises(SecretResolutionError, match="KAPY_SECRET_ENCRYPTION_KEY"):
        plain_mgr.resolve(stored_enc)

    # Plain fallback when encryption key unset + unknown stored scheme rejected
    stored_plain = plain_mgr.protect("sk-dev-plain")
    assert stored_plain == "plain:sk-dev-plain"
    assert plain_mgr.redact(stored_plain) == ("****", True)
    assert plain_mgr.resolve(stored_plain) == "sk-dev-plain"

    with pytest.raises(SecretResolutionError, match="Unsupported stored secret"):
        plain_mgr.resolve("unknown:abc")


async def test_in_memory_sqlite_engine_uses_static_pool_and_foreign_keys() -> None:
    """Verify sqlite+aiosqlite:///:memory: shares schema across sessions with FK enforcement."""
    engine = create_async_db_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(target_metadata.create_all)

        session_maker = create_session_maker(engine)
        repo = KapyRepository(session_maker, SecretManager(None))
        provider = await repo.create_provider(name="mem-openai", kind="openai")
        fetched = await repo.get_provider(provider.id)
        assert fetched is not None
        assert fetched.name == "mem-openai"

        async with session_maker() as session:
            fk = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            assert fk == 1
    finally:
        await engine.dispose()


async def test_postgres_engine_driver_and_pool_pre_ping_without_connecting() -> None:
    """Constructing a PostgreSQL engine resolves psycopg driver and enables pool_pre_ping."""
    engine = create_async_db_engine("postgresql://user:pw@localhost:5432/kapy")
    try:
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.sync_engine.pool._pre_ping is True
    finally:
        await engine.dispose()
