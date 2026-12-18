"""Internal Kaly SPI callback, fail-closed auth, persistence, health, and logging tests."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kapy.app import StructuredJSONFormatter, create_app
from kapy.config import ADMISSION_CREDENTIAL_TTL_SECONDS

from .conftest import build_test_app, make_settings, run_alembic_upgrade


def test_internal_routes_fail_closed_when_token_unset_or_invalid(tmp_path: Path) -> None:
    """Internal SPI routes must return 401 when KAPY_INTERNAL_TOKEN is unset, missing, or wrong."""
    # Unset internal_token -> fail closed (401) even if caller supplies a header.
    app_unset = build_test_app(tmp_path / "unset.sqlite3", internal_token=None)
    with TestClient(app_unset) as client:
        for headers in ({}, {"X-Kapy-Internal-Token": "anything"}):
            r1 = client.post(
                "/internal/kaly/wake-admission",
                json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": "agt_1"},
                headers=headers,
            )
            assert r1.status_code == 401
            assert r1.json()["code"] == "unauthorized"
            r2 = client.post(
                "/internal/kaly/actor-callbacks",
                json={"event_type": "turn_ended", "payload": {}},
                headers=headers,
            )
            assert r2.status_code == 401
            assert r2.json()["code"] == "unauthorized"

    # Configured internal_token -> rejects missing AND wrong header on BOTH internal endpoints.
    app_set = build_test_app(tmp_path / "set.sqlite3", internal_token="top-secret-internal")
    with TestClient(app_set) as client:
        for bad_headers in ({}, {"X-Kapy-Internal-Token": "wrong"}):
            wake_resp = client.post(
                "/internal/kaly/wake-admission",
                json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": "agt_1"},
                headers=bad_headers,
            )
            assert wake_resp.status_code == 401
            assert wake_resp.json()["code"] == "unauthorized"

            cb_resp = client.post(
                "/internal/kaly/actor-callbacks",
                json={"event_type": "turn_ended", "payload": {}},
                headers=bad_headers,
            )
            assert cb_resp.status_code == 401
            assert cb_resp.json()["code"] == "unauthorized"

        # Valid token succeeds idempotently on actor-callbacks.
        payload = {
            "event_type": "turn_ended",
            "payload": {"thread_id": "th_1"},
            "event_id": "evt_1",
            "idempotency_key": "idem_1",
        }
        good_headers = {"X-Kapy-Internal-Token": "top-secret-internal"}
        for _ in range(2):
            ok = client.post(
                "/internal/kaly/actor-callbacks",
                json=payload,
                headers=good_headers,
            )
            assert ok.status_code == 200
            assert ok.json() == {
                "status": "accepted",
                "event_type": "turn_ended",
                "idempotency_key": "idem_1",
            }


def test_wake_admission_full_decision_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify wake-admission 200 (encrypted/env/file/none), 404, 403 archived, 503, and LD-9."""
    internal_headers = {"X-Kapy-Internal-Token": "int-secret"}
    app = build_test_app(
        tmp_path / "admission.sqlite3",
        internal_token="int-secret",
        secret_encryption_key="admission-master-key",
    )

    with TestClient(app) as client:
        # Missing profile_id -> 404 agent_not_found
        r_missing_pid = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1"},
            headers=internal_headers,
        )
        assert r_missing_pid.status_code == 404
        assert r_missing_pid.json()["code"] == "agent_not_found"

        # Unknown agent -> 404 agent_not_found
        r_unknown = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": "agt_missing"},
            headers=internal_headers,
        )
        assert r_unknown.status_code == 404
        assert r_unknown.json()["code"] == "agent_not_found"

        # Create provider (encrypted raw key), machine profile (with snapshot_ref), and agent.
        prov = client.post(
            "/api/providers",
            json={
                "name": "openai",
                "kind": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key_ref": "sk-resolved-secret",
                "extra_headers_json": {"X-Custom": "val"},
            },
        ).json()
        mp = client.post(
            "/api/machine-profiles",
            json={
                "name": "local-box",
                "backend": "local",
                "ownership_mode": "managed",
                "opensol_config_json": {"root": "/tmp/box"},
                "default_sandbox_spec_json": {"snapshot_ref": "snap_v1"},
                "opensol_connection_config_json": None,
                "opensol_process_manager_config_json": {"backend": "pueue"},
                "daemon_dial_json": {"mode": "local_uds", "port": 0},
                "idle_stop_ttl_seconds": 300,
                "max_keep_awake_seconds": 1200,
            },
        ).json()
        agent = client.post(
            "/api/agents",
            json={
                "name": "assistant",
                "provider_id": prov["id"],
                "model": "gpt-5",
                "harness": "pydantic_ai",
                "machine_profile_id": mp["id"],
                "system_prompt": "Help clearly.",
                "tool_policies_json": {"exec": "allow"},
                "mcp_servers_json": [{"id": "s1", "url": "http://mcp"}],
            },
        ).json()

        # Allowed wake-admission -> 200 with complete runtime_config and ephemeral_credentials.
        before = time.time()
        admit = client.post(
            "/internal/kaly/wake-admission",
            json={
                "namespace": "default",
                "resource_group_id": "rg_1",
                "thread_id": "th_1",
                "profile_id": agent["id"],
                "purpose": "wake",
            },
            headers=internal_headers,
        )
        after = time.time()
        assert admit.status_code == 200
        data = admit.json()
        assert data["config_hash"] == agent["active_snapshot_hash"]
        assert data["snapshot_ref"] == "snap_v1"
        assert (
            before + ADMISSION_CREDENTIAL_TTL_SECONDS
            <= data["expires_at_epoch"]
            <= after + ADMISSION_CREDENTIAL_TTL_SECONDS
        )

        # Full runtime_config shape (LD-6: provider strictly omits api_key & extra_headers).
        assert data["runtime_config"] == {
            "agent_id": agent["id"],
            "agent_name": "assistant",
            "model": "gpt-5",
            "harness": "pydantic_ai",
            "system_prompt": "Help clearly.",
            "tool_policies": {"exec": "allow"},
            "mcp_servers": [{"id": "s1", "url": "http://mcp"}],
            "provider": {
                "id": prov["id"],
                "name": "openai",
                "kind": "openai",
                "base_url": "https://api.openai.com/v1",
            },
            "machine_profile": {
                "id": mp["id"],
                "profile_id": mp["id"],
                "name": "local-box",
                "backend": "local",
                "ownership_mode": "managed",
                "opensol_config": {"root": "/tmp/box"},
                "default_sandbox_spec": {},
                "opensol_connection_config": None,
                "opensol_process_manager_config": {"backend": "pueue"},
                "daemon_dial": mp["daemon_dial_json"],
                "idle_stop_ttl_seconds": 300,
                "max_keep_awake_seconds": 1200,
            },
        }
        assert data["ephemeral_credentials"] == {
            "provider_kind": "openai",
            "api_key": "sk-resolved-secret",
            "base_url": "https://api.openai.com/v1",
            "extra_headers": {"X-Custom": "val"},
        }

        # LD-9: editing agent updates active_snapshot_hash and runtime_config on next admission.
        updated_agent = client.patch(
            f"/api/agents/{agent['id']}",
            json={"system_prompt": "Help even more clearly."},
        ).json()
        admit_v2 = client.post(
            "/internal/kaly/wake-admission",
            json={
                "resource_group_id": "rg_1",
                "thread_id": "th_1",
                "profile_id": agent["id"],
                "last_config_hash": data["config_hash"],
                "purpose": "renew",
            },
            headers=internal_headers,
        )
        assert admit_v2.status_code == 200
        assert admit_v2.json()["config_hash"] == updated_agent["active_snapshot_hash"]
        assert admit_v2.json()["config_hash"] != data["config_hash"]
        assert admit_v2.json()["runtime_config"]["system_prompt"] == "Help even more clearly."

        # env:// secret resolution: 503 when unset, 200 when set.
        monkeypatch.delenv("KAPY_TEST_ADMISSION_ENV_KEY", raising=False)
        client.patch(
            f"/api/providers/{prov['id']}",
            json={"api_key_ref": "env://KAPY_TEST_ADMISSION_ENV_KEY"},
        )
        r_secret_fail = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": agent["id"]},
            headers=internal_headers,
        )
        assert r_secret_fail.status_code == 503
        assert r_secret_fail.json()["code"] == "secret_resolution_failed"

        monkeypatch.setenv("KAPY_TEST_ADMISSION_ENV_KEY", "sk-resolved-from-env")
        r_env_ok = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": agent["id"]},
            headers=internal_headers,
        )
        assert r_env_ok.status_code == 200
        assert r_env_ok.json()["ephemeral_credentials"]["api_key"] == "sk-resolved-from-env"

        # file:// secret resolution + agent without machine_profile -> 200 with snapshot_ref=None.
        key_file = tmp_path / "provider_secret.txt"
        key_file.write_text("sk-from-secret-file\n", encoding="utf-8")
        client.patch(
            f"/api/providers/{prov['id']}",
            json={"api_key_ref": f"file://{key_file}"},
        )
        client.patch(f"/api/agents/{agent['id']}", json={"machine_profile_id": None})
        admit_file = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": agent["id"]},
            headers=internal_headers,
        )
        assert admit_file.status_code == 200
        assert admit_file.json()["ephemeral_credentials"]["api_key"] == "sk-from-secret-file"
        assert admit_file.json()["runtime_config"]["machine_profile"] is None
        assert admit_file.json()["snapshot_ref"] is None

        # Provider with api_key_ref=None -> 200 with ephemeral_credentials.api_key == None.
        client.patch(f"/api/providers/{prov['id']}", json={"api_key_ref": None})
        admit_nokey = client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_1", "thread_id": "th_1", "profile_id": agent["id"]},
            headers=internal_headers,
        )
        assert admit_nokey.status_code == 200
        assert admit_nokey.json()["ephemeral_credentials"]["api_key"] is None

        # Removed legacy purpose="approved_action" -> 422 validation error.
        r_legacy_purpose = client.post(
            "/internal/kaly/wake-admission",
            json={
                "resource_group_id": "rg_1",
                "thread_id": "th_1",
                "profile_id": agent["id"],
                "purpose": "approved_action",
            },
            headers=internal_headers,
        )
        assert r_legacy_purpose.status_code == 422

        # Archived agent -> 403 agent_archived.
        client.patch(f"/api/agents/{agent['id']}", json={"status": "archived"})
        r_archived = client.post(
            "/internal/kaly/wake-admission",
            json={
                "resource_group_id": "rg_1",
                "thread_id": "th_1",
                "profile_id": agent["id"],
                "purpose": "renew",
            },
            headers=internal_headers,
        )
        assert r_archived.status_code == 403
        assert r_archived.json()["code"] == "agent_archived"


def test_restart_persistence_across_app_instances(tmp_path: Path) -> None:
    """Entities and encrypted secrets persist cleanly across process/lifespan restarts."""
    db_path = tmp_path / "persistent.sqlite3"
    db_url = run_alembic_upgrade(db_path)
    settings = make_settings(
        db_url,
        internal_token="restart-int-secret",
        secret_encryption_key="restart-master-key",
    )

    with TestClient(create_app(settings)) as first_client:
        prov = first_client.post(
            "/api/providers",
            json={"name": "persist-prov", "kind": "openai", "api_key_ref": "sk-persist-key"},
        ).json()
        mp = first_client.post(
            "/api/machine-profiles",
            json={"name": "persist-mp", "backend": "docker"},
        ).json()
        agent = first_client.post(
            "/api/agents",
            json={
                "name": "persist-agent",
                "provider_id": prov["id"],
                "model": "gpt-5",
                "machine_profile_id": mp["id"],
            },
        ).json()
        first_client.post(
            "/api/bookmarks",
            json={"channel_id": "ch_persist", "resource_group_id": "rg_p", "title": "Saved"},
        )

    # Fresh app & TestClient instance against the same SQLite database file.
    with TestClient(create_app(settings)) as second_client:
        assert second_client.get(f"/api/providers/{prov['id']}").json()["has_api_key"] is True
        assert second_client.get(f"/api/machine-profiles/{mp['id']}").json()["name"] == "persist-mp"
        assert (
            second_client.get(f"/api/agents/{agent['id']}").json()["active_snapshot_hash"]
            == agent["active_snapshot_hash"]
        )
        assert second_client.get("/api/bookmarks/ch_persist").json()["title"] == "Saved"

        admit = second_client.post(
            "/internal/kaly/wake-admission",
            json={"resource_group_id": "rg_p", "thread_id": "th_p", "profile_id": agent["id"]},
            headers={"X-Kapy-Internal-Token": "restart-int-secret"},
        )
        assert admit.status_code == 200
        assert admit.json()["ephemeral_credentials"]["api_key"] == "sk-persist-key"


def test_healthz_readyz_and_structured_logging(tmp_path: Path) -> None:
    """Verify /healthz, /readyz (DB + check_kaly + real unready DB), and JSON logging."""
    va_healthy = True

    def va_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            if va_healthy:
                return httpx.Response(200, json={"status": "ok"})
            raise httpx.ConnectError("Kaly down", request=request)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    app = build_test_app(tmp_path / "health.sqlite3", handler=va_handler)
    with TestClient(app) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {
            "status": "ok",
            "service": "kapy-backend",
            "kaly_base_url": "http://kaly.test:8000",
        }

        rz = client.get("/readyz")
        assert rz.status_code == 200
        assert rz.json()["status"] == "ready"
        assert rz.json()["checks"] == {"database": "ok"}

        rz_va = client.get("/readyz", params={"check_kaly": "true"})
        assert rz_va.status_code == 200
        assert rz_va.json()["checks"] == {"database": "ok", "kaly": "ok"}

        va_healthy = False
        rz_va_fail = client.get("/readyz", params={"check_kaly": "true"})
        assert rz_va_fail.status_code == 503
        assert rz_va_fail.json()["checks"] == {"database": "ok", "kaly": "error"}

    # Real behavior-boundary DB failure: SQLite URL pointing inside a nonexistent directory.
    unready_url = f"sqlite+aiosqlite:///{tmp_path / 'missing_parent_dir' / 'kapy.sqlite3'}"
    unready_app = create_app(make_settings(unready_url))
    with TestClient(unready_app) as client:
        rz_db_fail = client.get("/readyz")
        assert rz_db_fail.status_code == 503
        assert rz_db_fail.json()["status"] == "not_ready"
        assert rz_db_fail.json()["checks"] == {"database": "error"}

    # Verify structured JSON formatter produces valid JSON with extra fields.
    formatter = StructuredJSONFormatter()
    record = logging.LogRecord(
        name="kapy.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="sample_event",
        args=(),
        exc_info=None,
    )
    record.agent_id = "agt_123"
    parsed = json.loads(formatter.format(record))
    assert parsed["event"] == "sample_event"
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "kapy.test"
    assert parsed["agent_id"] == "agt_123"
    assert "ts" in parsed
