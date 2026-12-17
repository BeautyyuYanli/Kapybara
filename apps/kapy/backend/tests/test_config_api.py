"""HTTP CRUD, redaction, auth, and CORS tests for Kapy's /api/* configuration routes."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from .conftest import build_test_app


def test_providers_crud_and_secret_redaction(tmp_path: Path) -> None:
    """Verify provider CRUD, secret redaction, PATCH preservation, and 409/422 errors."""
    app = build_test_app(tmp_path / "providers.sqlite3")
    with TestClient(app) as client:
        # Reserved internal prefixes must be rejected with 422 on POST.
        bad = client.post(
            "/api/providers",
            json={"name": "bad", "kind": "openai", "api_key_ref": "enc:v1:abc"},
        )
        assert bad.status_code == 422
        assert bad.json()["code"] == "validation_error"

        # Create provider with raw API key -> never returned in plaintext.
        created = client.post(
            "/api/providers",
            json={
                "name": "openai-prod",
                "kind": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key_ref": "sk-top-secret-value",
                "extra_headers_json": {"X-Org": "acme"},
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert body["id"].startswith("prov_")
        assert body["api_key_ref"] == "enc:v1:****"
        assert body["has_api_key"] is True
        assert "sk-top-secret-value" not in created.text

        provider_id = body["id"]

        # Duplicate name -> 409 Conflict.
        dup = client.post(
            "/api/providers",
            json={"name": "openai-prod", "kind": "openai"},
        )
        assert dup.status_code == 409
        assert dup.json()["code"] == "conflict"

        # Reserved internal prefix rejected on PATCH with 422 validation_error.
        bad_patch = client.patch(
            f"/api/providers/{provider_id}",
            json={"api_key_ref": "plain:forged"},
        )
        assert bad_patch.status_code == 422
        assert bad_patch.json()["code"] == "validation_error"

        # List and GET never leak plaintext key.
        listed = client.get("/api/providers")
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        assert "sk-top-secret-value" not in listed.text

        fetched = client.get(f"/api/providers/{provider_id}")
        assert fetched.status_code == 200
        assert fetched.json()["api_key_ref"] == "enc:v1:****"

        # PATCH unrelated field preserves stored secret.
        patched = client.patch(
            f"/api/providers/{provider_id}",
            json={"base_url": "https://gateway.example.com/v1"},
        )
        assert patched.status_code == 200
        assert patched.json()["base_url"] == "https://gateway.example.com/v1"
        assert patched.json()["api_key_ref"] == "enc:v1:****"
        assert patched.json()["has_api_key"] is True

        # PATCH to env:// reference shows reference only.
        patched_env = client.patch(
            f"/api/providers/{provider_id}",
            json={"api_key_ref": "env://OPENAI_API_KEY"},
        )
        assert patched_env.status_code == 200
        assert patched_env.json()["api_key_ref"] == "env://OPENAI_API_KEY"
        assert patched_env.json()["has_api_key"] is True

        # PATCH api_key_ref to null clears key; null on non-nullable name -> 422.
        assert client.patch(f"/api/providers/{provider_id}", json={"name": None}).status_code == 422
        cleared = client.patch(
            f"/api/providers/{provider_id}",
            json={"api_key_ref": None},
        )
        assert cleared.status_code == 200
        assert cleared.json()["api_key_ref"] is None
        assert cleared.json()["has_api_key"] is False

        # Delete provider -> 204, subsequent GET -> 404.
        deleted = client.delete(f"/api/providers/{provider_id}")
        assert deleted.status_code == 204
        assert client.get(f"/api/providers/{provider_id}").status_code == 404


def test_machine_profiles_agents_and_bookmarks_crud(tmp_path: Path) -> None:
    """Verify full CRUD across machine profiles, agents (with hash & status), and bookmarks."""
    app = build_test_app(tmp_path / "entities.sqlite3")
    with TestClient(app) as client:
        prov = client.post(
            "/api/providers",
            json={"name": "anthropic", "kind": "anthropic", "api_key_ref": "env://ANTHROPIC_KEY"},
        ).json()

        mp = client.post(
            "/api/machine-profiles",
            json={
                "name": "e2b-standard",
                "backend": "e2b",
                "ownership_mode": "managed",
                "opensol_config_json": {"template": "base"},
                "default_sandbox_spec_json": {"snapshot_ref": "snap_base_v1"},
                "daemon_dial_json": {"mode": "opensol_expose", "port": 8780},
                "idle_stop_ttl_seconds": 600,
                "max_keep_awake_seconds": 1800,
            },
        )
        assert mp.status_code == 201
        mp_body = mp.json()
        assert mp_body["id"].startswith("mp_")
        assert mp_body["backend"] == "e2b"
        assert mp_body["ownership_mode"] == "managed"
        assert mp_body["daemon_dial_json"]["mode"] == "opensol_expose"

        # Open backend string (not in any hardcoded enum) is accepted; legacy oar_landlock rejected!
        mp_open = client.post(
            "/api/machine-profiles",
            json={
                "name": "daytona-cloud",
                "backend": "daytona",
                "ownership_mode": "managed",
                "opensol_config_json": {"target": "us"},
                "daemon_dial_json": {"mode": "none"},
            },
        )
        assert mp_open.status_code == 201
        assert mp_open.json()["backend"] == "daytona"
        assert client.delete(f"/api/machine-profiles/{mp_open.json()['id']}").status_code == 204

        mp_landlock = client.post(
            "/api/machine-profiles",
            json={
                "name": "bad-landlock",
                "backend": "local",
                "daemon_dial_json": {"mode": "local_uds", "oar_landlock": True},
            },
        )
        assert mp_landlock.status_code == 422
        landlock_errs = mp_landlock.json()["detail"]
        assert any(
            err.get("type") == "extra_forbidden"
            and list(err.get("loc", []))[-2:] == ["daemon_dial_json", "oar_landlock"]
            for err in landlock_errs
        ), landlock_errs

        # Legacy top-level fields rejected with 422 extra_forbidden on both POST and PATCH.
        for legacy_field, legacy_val in (
            ("transport_dial_mode", "docker_net"),
            ("config_json", {"region": "us"}),
            ("default_spec_json", {"image": "alpine"}),
        ):
            bad_create = client.post(
                "/api/machine-profiles",
                json={
                    "name": f"bad-{legacy_field}",
                    "backend": "docker",
                    legacy_field: legacy_val,
                },
            )
            assert bad_create.status_code == 422
            create_errs = bad_create.json()["detail"]
            assert any(
                err.get("type") == "extra_forbidden"
                and list(err.get("loc", []))[-1] == legacy_field
                for err in create_errs
            ), create_errs

            bad_patch = client.patch(
                f"/api/machine-profiles/{mp_body['id']}",
                json={legacy_field: legacy_val},
            )
            assert bad_patch.status_code == 422
            patch_errs = bad_patch.json()["detail"]
            assert any(
                err.get("type") == "extra_forbidden"
                and list(err.get("loc", []))[-1] == legacy_field
                for err in patch_errs
            ), patch_errs

        # Minimal local_uds profile must NOT materialize port=8780 or daemon_binary="kaly-machine".
        mp_local = client.post(
            "/api/machine-profiles",
            json={
                "name": "local-minimal",
                "backend": "local",
                "ownership_mode": "managed",
                "daemon_dial_json": {"mode": "local_uds"},
            },
        )
        assert mp_local.status_code == 201
        assert mp_local.json()["daemon_dial_json"] == {"mode": "local_uds"}
        mp_local_patch = client.patch(
            f"/api/machine-profiles/{mp_local.json()['id']}",
            json={"daemon_dial_json": {"mode": "local_uds"}},
        )
        assert mp_local_patch.status_code == 200
        assert mp_local_patch.json()["daemon_dial_json"] == {"mode": "local_uds"}
        assert client.delete(f"/api/machine-profiles/{mp_local.json()['id']}").status_code == 204

        # GET list and GET by id (200 + 404) for machine profiles.
        mp_list = client.get("/api/machine-profiles")
        assert mp_list.status_code == 200
        assert [row["id"] for row in mp_list.json()] == [mp_body["id"]]
        mp_get = client.get(f"/api/machine-profiles/{mp_body['id']}")
        assert mp_get.status_code == 200
        assert mp_get.json()["name"] == "e2b-standard"
        assert client.get("/api/machine-profiles/mp_missing").status_code == 404

        mp_updated = client.patch(
            f"/api/machine-profiles/{mp_body['id']}",
            json={"idle_stop_ttl_seconds": 1200},
        )
        assert mp_updated.status_code == 200
        assert mp_updated.json()["idle_stop_ttl_seconds"] == 1200

        # Creating agent with missing provider_id or machine_profile_id -> 404.
        bad_agent_prov = client.post(
            "/api/agents",
            json={"name": "orphan", "provider_id": "prov_missing", "model": "claude-sonnet-4"},
        )
        assert bad_agent_prov.status_code == 404
        assert bad_agent_prov.json()["code"] == "not_found"

        bad_agent_mp = client.post(
            "/api/agents",
            json={
                "name": "orphan-mp",
                "provider_id": prov["id"],
                "model": "claude-sonnet-4",
                "machine_profile_id": "mp_missing",
            },
        )
        assert bad_agent_mp.status_code == 404
        assert bad_agent_mp.json()["code"] == "not_found"

        # Create agent bound to provider and machine profile.
        agent_resp = client.post(
            "/api/agents",
            json={
                "name": "research-agent",
                "provider_id": prov["id"],
                "model": "claude-sonnet-4",
                "harness": "pydantic_ai",
                "machine_profile_id": mp_body["id"],
                "system_prompt": "You are thorough.",
                "tool_policies_json": {"shell": "require_approval"},
                "mcp_servers_json": [{"id": "docs", "url": "http://docs.mcp"}],
            },
        )
        assert agent_resp.status_code == 201
        agent = agent_resp.json()
        assert agent["id"].startswith("agt_")
        assert agent["active_snapshot_hash"].startswith("sha256:")
        initial_hash = agent["active_snapshot_hash"]

        # Provider referenced by agent cannot be deleted -> 409.
        assert client.delete(f"/api/providers/{prov['id']}").status_code == 409

        # PATCH changing only name and status does NOT change active_snapshot_hash.
        meta_only = client.patch(
            f"/api/agents/{agent['id']}",
            json={"name": "research-agent-renamed", "status": "archived"},
        )
        assert meta_only.status_code == 200
        assert meta_only.json()["name"] == "research-agent-renamed"
        assert meta_only.json()["status"] == "archived"
        assert meta_only.json()["active_snapshot_hash"] == initial_hash

        # PATCH with missing provider_id or machine_profile_id -> 404.
        assert (
            client.patch(
                f"/api/agents/{agent['id']}", json={"provider_id": "prov_missing"}
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/agents/{agent['id']}", json={"machine_profile_id": "mp_missing"}
            ).status_code
            == 404
        )

        # Updating system_prompt recomputes active_snapshot_hash.
        agent_patched = client.patch(
            f"/api/agents/{agent['id']}",
            json={"system_prompt": "You are concise and thorough."},
        )
        assert agent_patched.status_code == 200
        assert agent_patched.json()["active_snapshot_hash"] != initial_hash

        # Explicit null on non-nullable field -> 422 (via Pydantic schema validation).
        assert client.patch(f"/api/agents/{agent['id']}", json={"name": None}).status_code == 422

        # Explicit null on nullable machine_profile_id unbinds cleanly and updates hash.
        unbind_resp = client.patch(
            f"/api/agents/{agent['id']}",
            json={"machine_profile_id": None},
        )
        assert unbind_resp.status_code == 200
        assert unbind_resp.json()["machine_profile_id"] is None
        assert unbind_resp.json()["active_snapshot_hash"] != agent_patched.json()[
            "active_snapshot_hash"
        ]

        # Rebind machine profile before testing cascade SET NULL on profile deletion.
        rebind_resp = client.patch(
            f"/api/agents/{agent['id']}",
            json={"machine_profile_id": mp_body["id"]},
        )
        assert rebind_resp.status_code == 200
        assert rebind_resp.json()["machine_profile_id"] == mp_body["id"]

        # Status filtering on GET /api/agents
        assert client.get("/api/agents", params={"status": "active"}).json() == []
        archived = client.get("/api/agents", params={"status": "archived"}).json()
        assert len(archived) == 1 and archived[0]["id"] == agent["id"]

        # Deleting machine profile succeeds and clears agent.machine_profile_id + updates hash.
        pre_delete_hash = rebind_resp.json()["active_snapshot_hash"]
        assert client.delete(f"/api/machine-profiles/{mp_body['id']}").status_code == 204
        refreshed = client.get(f"/api/agents/{agent['id']}").json()
        assert refreshed["machine_profile_id"] is None
        assert refreshed["active_snapshot_hash"] != pre_delete_hash

        # Deleting agent unlocks provider deletion.
        assert client.delete(f"/api/agents/{agent['id']}").status_code == 204
        assert client.delete(f"/api/providers/{prov['id']}").status_code == 204

        # Bookmarks CRUD + resource_group_id filter
        bm1 = client.post(
            "/api/bookmarks",
            json={"channel_id": "ch_1", "resource_group_id": "rg_a", "title": "Main"},
        )
        assert bm1.status_code == 201
        assert (
            client.post(
                "/api/bookmarks",
                json={"channel_id": "ch_1", "resource_group_id": "rg_a"},
            ).status_code
            == 409
        )
        client.post(
            "/api/bookmarks",
            json={"channel_id": "ch_2", "resource_group_id": "rg_b", "title": "Other"},
        )
        rg_a = client.get("/api/bookmarks", params={"resource_group_id": "rg_a"}).json()
        assert [row["channel_id"] for row in rg_a] == ["ch_1"]

        bm1_patch = client.patch("/api/bookmarks/ch_1", json={"title": "Renamed"})
        assert bm1_patch.status_code == 200
        assert bm1_patch.json()["title"] == "Renamed"
        assert client.delete("/api/bookmarks/ch_1").status_code == 204
        assert client.get("/api/bookmarks/ch_1").status_code == 404


def test_optional_web_token_enforced_on_config_and_proxy_routes_and_cors(tmp_path: Path) -> None:
    """Verify KAPY_WEB_TOKEN guards both config_router and proxy_http_router, plus CORS."""
    upstream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json={"proxied": request.url.path})

    app = build_test_app(
        tmp_path / "auth.sqlite3",
        handler=handler,
        web_token="web-secret-123",
        cors_origins=["http://localhost:5173"],
    )
    with TestClient(app) as client:
        # Missing / invalid bearer rejected on BOTH config_router and proxy_http_router.
        for method, path, payload in (
            ("GET", "/api/providers", None),
            ("GET", "/api/threads/th_1", None),
            ("POST", "/api/machines/m_1/exec", {"cmd": "ls"}),
        ):
            no_auth = client.request(method, path, json=payload)
            assert no_auth.status_code == 401
            assert no_auth.headers.get("www-authenticate") == "Bearer"
            assert no_auth.json()["code"] == "unauthorized"

            bad_auth = client.request(
                method, path, json=payload, headers={"Authorization": "Bearer wrong"}
            )
            assert bad_auth.status_code == 401
            assert bad_auth.headers.get("www-authenticate") == "Bearer"

        # Rejected proxy requests must never hit upstream Kaly.
        assert upstream_calls == []

        auth_headers = {
            "Authorization": "Bearer web-secret-123",
            "Origin": "http://localhost:5173",
        }
        good_cfg = client.get("/api/providers", headers=auth_headers)
        assert good_cfg.status_code == 200
        assert good_cfg.headers.get("access-control-allow-origin") == "http://localhost:5173"

        good_thread = client.get("/api/threads/th_1", headers=auth_headers)
        assert good_thread.status_code == 200
        assert good_thread.json() == {"proxied": "/v3/threads/th_1"}

        good_exec = client.post("/api/machines/m_1/exec", json={"cmd": "ls"}, headers=auth_headers)
        assert good_exec.status_code == 200
        assert good_exec.json() == {"proxied": "/v3/machines/m_1/exec"}
        assert upstream_calls == ["GET /v3/threads/th_1", "POST /v3/machines/m_1/exec"]

        # /healthz remains unauthenticated.
        assert client.get("/healthz").status_code == 200

    # When cors_origins is empty, CORSMiddleware is not attached.
    no_cors_app = build_test_app(tmp_path / "nocors.sqlite3", cors_origins=[])
    with TestClient(no_cors_app) as client:
        resp = client.get("/api/providers", headers={"Origin": "http://localhost:5173"})
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers


def test_machine_profile_patch_null_validation_and_falsy_daemon_dial_fields(
    tmp_path: Path,
) -> None:
    """P2-5: _validate_non_null rejects null on required fields; _dump_daemon_dial keeps falsy."""
    app = build_test_app(tmp_path / "mp_edge.sqlite3")
    with TestClient(app) as client:
        # Falsy port=0, enable_files=False, enable_oar=False MUST be preserved in daemon_dial_json!
        created = client.post(
            "/api/machine-profiles",
            json={
                "name": "falsy-dial",
                "backend": "local",
                "ownership_mode": "managed",
                "opensol_config_json": {},
                "default_sandbox_spec_json": {},
                "opensol_connection_config_json": {"backend": "ssh"},
                "opensol_process_manager_config_json": {"backend": "tmux"},
                "daemon_dial_json": {
                    "mode": "local_uds",
                    "port": 0,
                    "enable_files": False,
                    "enable_oar": False,
                },
            },
        )
        assert created.status_code == 201
        body = created.json()
        mp_id = body["id"]
        assert body["daemon_dial_json"]["port"] == 0
        assert body["daemon_dial_json"]["enable_files"] is False
        assert body["daemon_dial_json"]["enable_oar"] is False

        # Explicit null on non-nullable fields rejected with 422 (_validate_non_null)!
        for field_name in (
            "name",
            "backend",
            "ownership_mode",
            "opensol_config_json",
            "default_sandbox_spec_json",
            "daemon_dial_json",
            "idle_stop_ttl_seconds",
            "max_keep_awake_seconds",
        ):
            r_null = client.patch(f"/api/machine-profiles/{mp_id}", json={field_name: None})
            assert r_null.status_code == 422, f"Expected 422 for {field_name}=None"

        # Explicit null on nullable Layer-2 / Layer-3 fields clears them cleanly!
        cleared = client.patch(
            f"/api/machine-profiles/{mp_id}",
            json={
                "opensol_connection_config_json": None,
                "opensol_process_manager_config_json": None,
            },
        )
        assert cleared.status_code == 200
        assert cleared.json()["opensol_connection_config_json"] is None
        assert cleared.json()["opensol_process_manager_config_json"] is None
