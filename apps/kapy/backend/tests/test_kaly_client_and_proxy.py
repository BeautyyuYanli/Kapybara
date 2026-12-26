"""External Kaly API v3 HTTP client and /api/* proxy route contract tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from kapy.kaly_client import (
    KalyHTTPClient,
    KalyHTTPStatusError,
    KalyTransportError,
)

from .conftest import build_test_app

_STRICT_ALLOWED_JSON_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/v3/resource-groups"),
        ("GET", "/v3/resource-groups/rg_1"),
        ("GET", "/v3/resource-groups/rg_1/channels"),
        ("GET", "/v3/resource-groups/rg_1/threads"),
        ("POST", "/v3/resource-groups/rg_1/credits"),
        ("POST", "/v3/resource-groups/rg_1/retire"),
        ("POST", "/v3/channels"),
        ("GET", "/v3/channels/ch_created_1"),
        ("PATCH", "/v3/channels/ch_created_1"),
        ("POST", "/v3/channels/ch_created_1/members"),
        ("DELETE", "/v3/channels/ch_created_1/members"),
        ("POST", "/v3/member/channels/ch_created_1/messages"),
        ("GET", "/v3/channels/ch_created_1/messages"),
        ("POST", "/v3/channels/ch_created_1/archive"),
        ("POST", "/v3/threads"),
        ("GET", "/v3/threads/th_1"),
        ("GET", "/v3/threads/th_1/events"),
        ("POST", "/v3/threads/th_1/inbox"),
        ("POST", "/v3/threads/th_1/poll"),
        ("POST", "/v3/threads/th_1/machines"),
        ("DELETE", "/v3/threads/th_1/machines/m_1"),
        ("POST", "/v3/threads/th_1/cancel"),
        ("POST", "/v3/threads/th_1/withdraw"),
        ("POST", "/v3/threads/th_1/compact"),
        ("POST", "/v3/threads/th_1/rebuild-context"),
        ("POST", "/v3/threads/th_1/archive"),
        ("GET", "/v3/switchboard/endpoints/thread:th_1"),
        ("PATCH", "/v3/switchboard/endpoints/thread:th_1"),
        ("POST", "/v3/switchboard/endpoints/thread:th_1/sources"),
        ("DELETE", "/v3/switchboard/endpoints/thread:th_1/sources"),
        ("POST", "/v3/switchboard/endpoints/thread:th_1/inbox"),
        ("POST", "/v3/switchboard/endpoints/thread:th_1/poll"),
        ("POST", "/v3/switchboard/endpoints/thread:th_1/withdraw"),
        ("GET", "/v3/machine-backends"),
        ("POST", "/v3/resource-groups/rg_1/machines"),
        ("GET", "/v3/resource-groups/rg_1/machines"),
        ("GET", "/v3/machines/m_1"),
        ("POST", "/v3/machines/m_1/fork"),
        ("POST", "/v3/machines/m_1/exec"),
        ("POST", "/v3/machines/m_1/keep-awake"),
        ("POST", "/v3/machines/m_1/files/list"),
        ("POST", "/v3/machines/m_1/files/read"),
        ("POST", "/v3/machines/m_1/files/write"),
        ("POST", "/v3/machines/m_1/snapshots"),
        ("DELETE", "/v3/snapshots/snap_1"),
        ("DELETE", "/v3/snapshots/snap_204"),
        ("POST", "/v3/machines/m_1/retire"),
        ("POST", "/v3/messages/search"),
        ("POST", "/v3/revocations"),
        ("POST", "/v3/tombstones"),
    }
)


def _make_strict_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.path)
        calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": list(request.url.params.multi_items()),
                "auth": request.headers.get("authorization"),
                "x_kaly_member": request.headers.get("x-kaly-member"),
                "x_kaly_namespace": request.headers.get("x-kaly-namespace"),
                "x_kaly_display_name": request.headers.get("x-kaly-display-name"),
                "content_type": request.headers.get("content-type"),
                "content_disposition": request.headers.get("content-disposition"),
                "body": request.content,
            }
        )

        if key == ("POST", "/v3/machines/m_1/files/upload"):
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "uploaded_bytes": len(request.content),
                        "path_param": request.url.params.get("path"),
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

        if key == ("POST", "/v3/machines/m_1/files/download"):
            return httpx.Response(
                200,
                content=b"\x00\x01PNG_BINARY_DATA\xff",
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": 'attachment; filename="artifact.bin"',
                },
            )

        assert key in _STRICT_ALLOWED_JSON_ROUTES, f"Unexpected upstream call: {key}"

        if key == ("POST", "/v3/channels"):
            payload = json.loads(request.content or b"{}")
            rg_id = payload.get("resource_group_id", "rg_1")
            channel_id = "ch_created_1" if rg_id == "rg_1" else f"ch_{rg_id}"
            return httpx.Response(
                201,
                json={
                    "channel_id": channel_id,
                    "resource_group_id": rg_id,
                    "status": "active",
                },
            )

        if key == ("POST", "/v3/threads"):
            payload = json.loads(request.content or b"{}")
            return httpx.Response(
                201,
                json={
                    "thread_id": "th_created_1",
                    "resource_group_id": payload.get("resource_group_id", "rg_1"),
                    "channel_memberships": payload.get("channel_memberships", []),
                    "status": "idle",
                },
            )

        if key == ("POST", "/v3/member/channels/ch_created_1/messages"):
            payload = json.loads(request.content or b"{}")
            member_header = request.headers.get("x-kaly-member", "user:chat_user")
            actor_kind, _, actor_id = member_header.partition(":")
            display_name = payload.get("display_name") or request.headers.get("x-kaly-display-name")
            sender: dict[str, Any] = {"kind": actor_kind, "id": actor_id}
            if display_name:
                sender["display_name"] = display_name
            raw_content = payload.get("content")
            content_obj = (
                raw_content if isinstance(raw_content, dict) else {"text": str(raw_content)}
            )
            to_list = list(payload.get("to") or [])
            msg_env = {
                "message_id": "msg_member_1",
                "channel_id": "ch_created_1",
                "seq": 1,
                "from": sender,
                "to": to_list,
                "reply_to": payload.get("reply_to"),
                "stream_id": payload.get("stream_id"),
                "hop_count": 0,
                "woken_members": to_list,
                "content": content_obj,
                "metadata": payload.get("metadata") or {},
                "idempotency_key": payload.get("idempotency_key"),
                "created_at": "2026-12-18T00:00:00Z",
            }
            return httpx.Response(
                201,
                json={
                    "message": msg_env,
                    "message_id": "msg_member_1",
                    "channel_id": "ch_created_1",
                    "seq": 1,
                    "created": True,
                    "woken_members": to_list,
                },
            )

        if key == ("DELETE", "/v3/snapshots/snap_204"):
            return httpx.Response(204)

        parsed_body = json.loads(request.content) if request.content else None
        return httpx.Response(
            200,
            json={
                "upstream_method": request.method,
                "upstream_path": request.url.path,
                "upstream_params": list(request.url.params.multi_items()),
                "upstream_body": parsed_body,
            },
        )

    return calls, handler


def _assert_proxied(
    client: TestClient,
    calls: list[dict[str, Any]],
    *,
    method: str,
    api_path: str,
    expected_v3_path: str,
    json_body: dict[str, Any] | None = None,
    params: list[tuple[str, str]] | None = None,
    expected_params: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Call an /api/* proxy route and strictly assert forwarded verb, path, params, body, echo."""
    before = len(calls)
    resp = client.request(
        method,
        api_path,
        json=json_body,
        params=tuple(params) if params is not None else None,
    )
    assert resp.status_code == 200, f"{method} {api_path} -> {resp.status_code}: {resp.text}"
    assert len(calls) == before + 1

    recorded = calls[-1]
    assert recorded["method"] == method
    assert recorded["path"] == expected_v3_path
    want_params = expected_params if expected_params is not None else (params or [])
    assert recorded["params"] == want_params
    forwarded_body = json.loads(recorded["body"]) if recorded["body"] else None
    assert forwarded_body == json_body

    data = resp.json()
    assert data == {
        "upstream_method": method,
        "upstream_path": expected_v3_path,
        "upstream_params": [list(pair) for pair in want_params],
        "upstream_body": json_body,
    }
    return data


def test_all_kaly_v3_proxy_endpoints_and_bookmark_sync(tmp_path: Path) -> None:
    """Strictly verify every /api/* -> /v3/* proxy endpoint, params, payloads, and bookmark sync."""
    calls, handler = _make_strict_recorder()
    app = build_test_app(
        tmp_path / "proxy.sqlite3",
        handler=handler,
        kaly_api_token="va-bearer-token",
    )

    with TestClient(app) as client:
        # ResourceGroups
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/resource-groups",
            expected_v3_path="/v3/resource-groups",
            json_body={"namespace": "default"},
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/resource-groups/rg_1",
            expected_v3_path="/v3/resource-groups/rg_1",
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/resource-groups/rg_1/channels",
            expected_v3_path="/v3/resource-groups/rg_1/channels",
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/resource-groups/rg_1/threads",
            expected_v3_path="/v3/resource-groups/rg_1/threads",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/resource-groups/rg_1/credits",
            expected_v3_path="/v3/resource-groups/rg_1/credits",
            json_body={"auto_wake_paused": True, "auto_wake_credits": 25},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/resource-groups/rg_1/retire",
            expected_v3_path="/v3/resource-groups/rg_1/retire",
        )

        # Channel create extracts `title` before forwarding & upserts local bookmark
        ch_resp = client.post(
            "/api/channels",
            json={
                "resource_group_id": "rg_1",
                "dispatch_policy": "targeted",
                "title": "Design Room",
            },
        )
        assert ch_resp.status_code == 200
        assert ch_resp.json() == {
            "channel_id": "ch_created_1",
            "resource_group_id": "rg_1",
            "status": "active",
        }
        assert calls[-1]["method"] == "POST"
        assert calls[-1]["path"] == "/v3/channels"
        assert json.loads(calls[-1]["body"]) == {
            "resource_group_id": "rg_1",
            "dispatch_policy": "targeted",
        }

        bm = client.get("/api/bookmarks/ch_created_1")
        assert bm.status_code == 200
        assert bm.json()["title"] == "Design Room"
        assert bm.json()["resource_group_id"] == "rg_1"

        # Channel CRUD, members (upsert POST & query-param DELETE), deliver, messages, archive
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/channels/ch_created_1",
            expected_v3_path="/v3/channels/ch_created_1",
        )
        _assert_proxied(
            client,
            calls,
            method="PATCH",
            api_path="/api/channels/ch_created_1",
            expected_v3_path="/v3/channels/ch_created_1",
            json_body={"dispatch_policy": "broadcast"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/channels/ch_created_1/members",
            expected_v3_path="/v3/channels/ch_created_1/members",
            json_body={"actor_kind": "user", "actor_id": "u_1", "role": "member"},
        )
        before_patch = len(calls)
        assert (
            client.patch(
                "/api/channels/ch_created_1/members",
                json={"actor_kind": "thread", "actor_id": "th_1", "role": "member"},
            ).status_code
            == 405
        )
        assert len(calls) == before_patch

        _assert_proxied(
            client,
            calls,
            method="DELETE",
            api_path="/api/channels/ch_created_1/members",
            expected_v3_path="/v3/channels/ch_created_1/members",
            params=[("actor_kind", "user"), ("actor_id", "u_1")],
        )
        before_bad_del = len(calls)
        assert client.delete("/api/channels/ch_created_1/members").status_code == 422
        assert len(calls) == before_bad_del

        # Deliver routes through kaly_member.MemberClient -> POST /v3/member/channels/{id}/messages
        assert not hasattr(KalyHTTPClient, "deliver_channel_message")
        deliv_resp = client.post(
            "/api/channels/ch_created_1/deliver",
            json={
                "idempotency_key": "k1",
                "from": {"kind": "user", "id": "u_1", "display_name": "Alice"},
                "to": ["thread:th_1"],
                "reply_to": "msg_prev_0",
                "priority_hint": "high",
                "content": {"text": "hi"},
                "metadata": {"source": "ui"},
            },
        )
        assert deliv_resp.status_code == 200
        deliv_data = deliv_resp.json()
        assert deliv_data["message_id"] == "msg_member_1"
        assert deliv_data["woken_members"] == ["thread:th_1"]
        assert calls[-1]["method"] == "POST"
        assert calls[-1]["path"] == "/v3/member/channels/ch_created_1/messages"
        assert calls[-1]["x_kaly_member"] == "user:u_1"
        assert calls[-1]["x_kaly_namespace"] == "default"
        assert calls[-1]["x_kaly_display_name"] == "Alice"
        assert json.loads(calls[-1]["body"]) == {
            "content": {"text": "hi"},
            "to": ["thread:th_1"],
            "reply_to": "msg_prev_0",
            "priority_hint": "high",
            "display_name": "Alice",
            "idempotency_key": "k1",
            "metadata": {"source": "ui"},
        }

        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/channels/ch_created_1/messages",
            expected_v3_path="/v3/channels/ch_created_1/messages",
            params=[
                ("after_seq", "10"),
                ("limit", "50"),
                ("target_member", "thread:th_1"),
            ],
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/channels/ch_created_1/archive",
            expected_v3_path="/v3/channels/ch_created_1/archive",
        )
        # Archive is pure pass-through and does not delete local bookmark.
        assert client.get("/api/bookmarks/ch_created_1").status_code == 200

        # Second channel in rg_2 to verify scoped tombstone cleanup later.
        ch_rg2 = client.post(
            "/api/channels",
            json={"resource_group_id": "rg_2", "title": "Other Room"},
        )
        assert ch_rg2.status_code == 200
        assert client.get("/api/bookmarks/ch_rg_2").status_code == 200

        # Thread create is pure pass-through: does not create or overwrite bookmarks.
        th_resp = client.post(
            "/api/threads",
            json={
                "resource_group_id": "rg_1",
                "profile_id": "agt_1",
                "channel_memberships": [
                    {"channel_id": "ch_created_1", "role": "member", "auto_wake": True}
                ],
            },
        )
        assert th_resp.status_code == 200
        assert th_resp.json()["thread_id"] == "th_created_1"
        assert calls[-1]["path"] == "/v3/threads"
        assert client.get("/api/bookmarks/ch_created_1").json()["title"] == "Design Room"
        assert len(client.get("/api/bookmarks").json()) == 2

        # Thread operations
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/threads/th_1",
            expected_v3_path="/v3/threads/th_1",
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/threads/th_1/events",
            expected_v3_path="/v3/threads/th_1/events",
            params=[
                ("after_seq", "3"),
                ("limit", "20"),
                ("event_types", "input_ingested,reply_committed"),
                ("turn_id", "turn_abc"),
            ],
            expected_params=[
                ("after_seq", "3"),
                ("limit", "20"),
                ("event_types", "input_ingested"),
                ("event_types", "reply_committed"),
                ("turn_id", "turn_abc"),
            ],
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/inbox",
            expected_v3_path="/v3/threads/th_1/inbox",
            json_body={"source_id": "direct:cli", "priority": "low", "content": {"text": "hi"}},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/poll",
            expected_v3_path="/v3/threads/th_1/poll",
        )
        # Switchboard v1 endpoints proxy
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/switchboard/endpoints/thread:th_1",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1",
        )
        _assert_proxied(
            client,
            calls,
            method="PATCH",
            api_path="/api/switchboard/endpoints/thread:th_1",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1",
            json_body={"low_max_defer_seconds": 120},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/switchboard/endpoints/thread:th_1/sources",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1/sources",
            json_body={"source_id": "direct:cli", "coalesce_low": False},
        )
        _assert_proxied(
            client,
            calls,
            method="DELETE",
            api_path="/api/switchboard/endpoints/thread:th_1/sources",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1/sources",
            params=[("source_id", "direct:cli")],
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/switchboard/endpoints/thread:th_1/inbox",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1/inbox",
            json_body={"source_id": "direct:cli", "priority": "high", "content": {"text": "now"}},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/switchboard/endpoints/thread:th_1/poll",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1/poll",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/switchboard/endpoints/thread:th_1/withdraw",
            expected_v3_path="/v3/switchboard/endpoints/thread:th_1/withdraw",
            json_body={"inbox_id": "inb_1"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/machines",
            expected_v3_path="/v3/threads/th_1/machines",
            json_body={"machine_id": "m_1", "alias": "box", "permissions": "rw"},
        )
        _assert_proxied(
            client,
            calls,
            method="DELETE",
            api_path="/api/threads/th_1/machines/m_1",
            expected_v3_path="/v3/threads/th_1/machines/m_1",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/cancel",
            expected_v3_path="/v3/threads/th_1/cancel",
            json_body={"mode": "cooperative"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/withdraw",
            expected_v3_path="/v3/threads/th_1/withdraw",
            json_body={"message_id": "msg_1"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/compact",
            expected_v3_path="/v3/threads/th_1/compact",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/rebuild-context",
            expected_v3_path="/v3/threads/th_1/rebuild-context",
        )
        before_removed = len(calls)
        assert client.post("/api/threads/th_1/actions/act_1/approve").status_code == 404
        assert len(calls) == before_removed

        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/threads/th_1/archive",
            expected_v3_path="/v3/threads/th_1/archive",
            json_body={"retire_exclusive_machines": True},
        )

        # Machines, Backends & Snapshots
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/machine-backends",
            expected_v3_path="/v3/machine-backends",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/resource-groups/rg_1/machines",
            expected_v3_path="/v3/resource-groups/rg_1/machines",
            json_body={
                "backend_type": "docker",
                "ownership_mode": "managed",
                "source": {"kind": "snapshot", "snapshot_id": "snap_1"},
            },
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/machines/m_1/fork",
            expected_v3_path="/v3/machines/m_1/fork",
            json_body={"fidelity": "filesystem_only"},
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/resource-groups/rg_1/machines",
            expected_v3_path="/v3/resource-groups/rg_1/machines",
        )
        _assert_proxied(
            client,
            calls,
            method="GET",
            api_path="/api/machines/m_1",
            expected_v3_path="/v3/machines/m_1",
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/machines/m_1/exec",
            expected_v3_path="/v3/machines/m_1/exec",
            json_body={"cmd": "ls -la"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/machines/m_1/keep-awake",
            expected_v3_path="/v3/machines/m_1/keep-awake",
            json_body={"duration_seconds": 300},
        )
        for op in ("list", "read", "write"):
            _assert_proxied(
                client,
                calls,
                method="POST",
                api_path=f"/api/machines/m_1/files/{op}",
                expected_v3_path=f"/v3/machines/m_1/files/{op}",
                json_body={"path": f"/workspace/{op}"},
            )
        before_invalid = len(calls)
        assert client.post("/api/machines/m_1/files/delete", json={}).status_code == 422
        assert len(calls) == before_invalid

        # Binary upload preserves raw bytes, query params, Content-Type, Content-Disposition.
        raw_payload = b"\x89PNG\r\n\x1a\nraw-bytes"
        up_resp = client.post(
            "/api/machines/m_1/files/upload",
            params={"path": "/workspace/img.png"},
            content=raw_payload,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="img.png"',
            },
        )
        assert up_resp.status_code == 200
        assert up_resp.json() == {
            "uploaded_bytes": len(raw_payload),
            "path_param": "/workspace/img.png",
        }
        assert calls[-1]["method"] == "POST"
        assert calls[-1]["path"] == "/v3/machines/m_1/files/upload"
        assert calls[-1]["params"] == [("path", "/workspace/img.png")]
        assert calls[-1]["body"] == raw_payload
        assert calls[-1]["content_type"] == "application/octet-stream"
        assert calls[-1]["content_disposition"] == 'attachment; filename="img.png"'

        # Binary download forwards JSON body + Content-Type and preserves binary response headers.
        dl_resp = client.post(
            "/api/machines/m_1/files/download",
            json={"path": "/workspace/img.png"},
        )
        assert dl_resp.status_code == 200
        assert calls[-1]["method"] == "POST"
        assert calls[-1]["path"] == "/v3/machines/m_1/files/download"
        assert calls[-1]["content_type"] == "application/json"
        assert json.loads(calls[-1]["body"]) == {"path": "/workspace/img.png"}
        assert dl_resp.content == b"\x00\x01PNG_BINARY_DATA\xff"
        assert dl_resp.headers["content-type"] == "application/octet-stream"
        assert dl_resp.headers["content-disposition"] == 'attachment; filename="artifact.bin"'

        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/machines/m_1/snapshots",
            expected_v3_path="/v3/machines/m_1/snapshots",
            json_body={"label": "v1"},
        )
        _assert_proxied(
            client,
            calls,
            method="DELETE",
            api_path="/api/snapshots/snap_1",
            expected_v3_path="/v3/snapshots/snap_1",
        )
        _assert_proxied(
            client,
            calls,
            method="DELETE",
            api_path="/api/snapshots/snap_1",
            expected_v3_path="/v3/snapshots/snap_1",
            params=[("backend_type", "docker")],
        )
        snap_204 = client.delete("/api/snapshots/snap_204")
        assert snap_204.status_code == 200
        assert snap_204.json() == {}
        assert calls[-1]["method"] == "DELETE"
        assert calls[-1]["path"] == "/v3/snapshots/snap_204"

        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/machines/m_1/retire",
            expected_v3_path="/v3/machines/m_1/retire",
        )

        # Search, revocations, and tombstones
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/messages/search",
            expected_v3_path="/v3/messages/search",
            json_body={"query": "hello", "target_member": "thread:th_1"},
        )
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/revocations",
            expected_v3_path="/v3/revocations",
            json_body={"resource_group_ids": ["rg_1"]},
        )

        # Namespace-scoped tombstone must NOT delete local bookmarks.
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/tombstones",
            expected_v3_path="/v3/tombstones",
            json_body={"scope_type": "namespace", "scope_id": "rg_1"},
        )
        assert client.get("/api/bookmarks/ch_created_1").status_code == 200
        assert client.get("/api/bookmarks/ch_rg_2").status_code == 200

        # Resource-group tombstone purges only matching local bookmarks.
        _assert_proxied(
            client,
            calls,
            method="POST",
            api_path="/api/tombstones",
            expected_v3_path="/v3/tombstones",
            json_body={"scope_type": "resource_group", "scope_id": "rg_1"},
        )
        assert client.get("/api/bookmarks/ch_created_1").status_code == 404
        assert client.get("/api/bookmarks/ch_rg_2").status_code == 200

        # Every upstream request carried Authorization: Bearer <token>.
        assert all(call["auth"] == "Bearer va-bearer-token" for call in calls)


def test_create_thread_without_channel_id_does_not_bookmark_thread_id(tmp_path: Path) -> None:
    """POST /api/threads must not fall back to `id` and store a thread ID as a channel bookmark."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v3/threads"
        return httpx.Response(201, json={"id": "th_only_id", "resource_group_id": "rg_1"})

    app = build_test_app(tmp_path / "thread_no_ch.sqlite3", handler=handler)
    with TestClient(app) as client:
        resp = client.post("/api/threads", json={"profile_id": "agt_1"})
        assert resp.status_code == 200
        assert resp.json() == {"id": "th_only_id", "resource_group_id": "rg_1"}
        assert client.get("/api/bookmarks").json() == []
        assert client.get("/api/bookmarks/th_only_id").status_code == 404


def test_proxy_input_validation_rejects_before_calling_kaly(tmp_path: Path) -> None:
    """Malformed JSON, non-object bodies, and invalid/overlong channel titles never hit upstream."""
    upstream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.path)
        return httpx.Response(200, json={})

    app = build_test_app(tmp_path / "proxy_val.sqlite3", handler=handler)
    with TestClient(app) as client:
        bad_json = client.post(
            "/api/channels",
            content=b"{bad json",
            headers={"Content-Type": "application/json"},
        )
        assert bad_json.status_code == 400
        assert bad_json.json()["detail"]["code"] == "invalid_json"

        non_obj = client.post("/api/channels", json=["not-an-object"])
        assert non_obj.status_code == 422
        assert non_obj.json()["detail"]["code"] == "validation_error"

        bad_title_type = client.post("/api/channels", json={"title": 123})
        assert bad_title_type.status_code == 422
        assert bad_title_type.json()["detail"]["code"] == "validation_error"

        overlong_title = client.post("/api/channels", json={"title": "x" * 256})
        assert overlong_title.status_code == 422
        assert overlong_title.json()["detail"]["code"] == "validation_error"

        # /api/channels/{id}/deliver Pydantic v2 validation rejects invalid sender/to/content.
        for bad_deliver in (
            {"from": "no_colon_actor", "content": "hi"},
            {"from": {"kind": "bad:kind", "id": "u1"}, "content": "hi"},
            {"from": {"kind": "   ", "id": "u1"}, "content": "hi"},
            {"from": {"kind": "user", "id": ""}, "content": "hi"},
            {"from": 123, "content": "hi"},
            {"to": "thread:th_1", "content": "hi"},
            {"to": [123], "content": "hi"},
            {"content": ["not-str-or-dict"]},
            {"metadata": ["not-a-dict"], "content": "hi"},
        ):
            r_bad = client.post("/api/channels/ch_1/deliver", json=bad_deliver)
            assert r_bad.status_code == 422, f"Expected 422 for {bad_deliver}, got {r_bad.text}"
            assert r_bad.json()["detail"]["code"] == "validation_error"

        assert upstream_calls == []


def test_kaly_member_deliver_error_and_default_sender_mapping(tmp_path: Path) -> None:
    """Verify MemberClient OBO error handlers (4xx/5xx, 504 timeout, 502 down) & sender forms."""
    seen_headers: list[dict[str, str]] = []

    def member_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        if request.url.path == "/v3/member/channels/ch_ok/messages":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "message_id": "msg_ok",
                        "channel_id": "ch_ok",
                        "seq": 1,
                        "from": {"kind": "user", "id": "chat_user"},
                        "to": [],
                        "reply_to": None,
                        "stream_id": None,
                        "hop_count": 0,
                        "woken_members": [],
                        "content": {"text": "ok", "attachments": []},
                        "metadata": {},
                        "created_at": "2026-12-18T00:00:00+00:00",
                    },
                    "message_id": "msg_ok",
                    "channel_id": "ch_ok",
                    "seq": 1,
                    "created": True,
                    "woken_members": [],
                },
            )
        if request.url.path == "/v3/member/channels/ch_403/messages":
            return httpx.Response(
                403,
                json={
                    "code": "channel_write_forbidden",
                    "message": "Observer cannot write",
                    "details": {"role": "observer"},
                },
            )
        if request.url.path == "/v3/member/channels/ch_timeout/messages":
            raise httpx.ReadTimeout("Member timeout", request=request)
        if request.url.path == "/v3/member/channels/ch_down/messages":
            raise httpx.ConnectError("Member down", request=request)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    app = build_test_app(
        tmp_path / "member_errors.sqlite3",
        handler=member_handler,
        kaly_api_token="obo-secret",
    )
    with TestClient(app) as client:
        # Omitted `from` defaults to user:chat_user; string `from` parses kind:id cleanly.
        r_default = client.post("/api/channels/ch_ok/deliver", json={"content": "hello"})
        assert r_default.status_code == 200
        assert seen_headers[-1]["x-kaly-member"] == "user:chat_user"
        assert seen_headers[-1]["x-kaly-namespace"] == "default"

        r_str_from = client.post(
            "/api/channels/ch_ok/deliver",
            json={"from": "user:alice", "namespace": "ns_custom", "content": "hi"},
        )
        assert r_str_from.status_code == 200
        assert seen_headers[-1]["x-kaly-member"] == "user:alice"
        assert seen_headers[-1]["x-kaly-namespace"] == "ns_custom"

        # KalyMemberHTTPError preserves status, code, message, detail, and details.
        r_403 = client.post("/api/channels/ch_403/deliver", json={"content": "blocked"})
        assert r_403.status_code == 403
        assert r_403.json() == {
            "code": "channel_write_forbidden",
            "message": "Observer cannot write",
            "detail": "Observer cannot write",
            "details": {"role": "observer"},
        }

        # KalyMemberTransportError maps TimeoutException -> 504 and ConnectError -> 502.
        r_504 = client.post("/api/channels/ch_timeout/deliver", json={"content": "slow"})
        assert r_504.status_code == 504
        assert r_504.json()["code"] == "kaly_timeout"

        r_502 = client.post("/api/channels/ch_down/deliver", json={"content": "offline"})
        assert r_502.status_code == 502
        assert r_502.json()["code"] == "kaly_unavailable"


def test_kaly_upstream_error_and_transport_mapping(tmp_path: Path) -> None:
    """Verify upstream 4xx/5xx preservation, non-JSON 200 -> 502, timeout -> 504, connect -> 502."""

    def error_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/threads/th_403":
            return httpx.Response(
                403, json={"code": "cross_namespace_forbidden", "detail": "Not allowed"}
            )
        if request.url.path == "/v3/threads/th_text_502":
            return httpx.Response(502, text="Upstream proxy text error")
        if request.url.path == "/v3/threads/th_non_json":
            return httpx.Response(200, text="<html>not json</html>")
        if request.url.path == "/v3/threads/th_timeout":
            raise httpx.ReadTimeout("Upstream timed out", request=request)
        if request.url.path == "/v3/threads/th_down":
            raise httpx.ConnectError("Connection refused", request=request)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    app = build_test_app(tmp_path / "errors.sqlite3", handler=error_handler)
    with TestClient(app) as client:
        r403 = client.get("/api/threads/th_403")
        assert r403.status_code == 403
        assert r403.json() == {"code": "cross_namespace_forbidden", "detail": "Not allowed"}

        r_text = client.get("/api/threads/th_text_502")
        assert r_text.status_code == 502
        assert r_text.json() == {
            "code": "kaly_error",
            "detail": "Upstream proxy text error",
        }

        r_non_json = client.get("/api/threads/th_non_json")
        assert r_non_json.status_code == 502
        assert r_non_json.json()["code"] == "kaly_unavailable"

        r504 = client.get("/api/threads/th_timeout")
        assert r504.status_code == 504
        assert r504.json()["code"] == "kaly_timeout"

        r502 = client.get("/api/threads/th_down")
        assert r502.status_code == 502
        assert r502.json()["code"] == "kaly_unavailable"


async def test_kaly_http_client_direct_ops_no_token_and_non_json() -> None:
    """Verify readyz, healthz, path escaping, omitted Authorization header, and non-JSON 200."""
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url.raw_path, "ascii"), request.headers.get("authorization")))
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v3/channels/bad_json":
            return httpx.Response(200, text="plain text")
        return httpx.Response(404, json={"detail": "Not found"})

    async with KalyHTTPClient(
        base_url="http://kaly.test:8000/",
        api_token=None,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert await client.healthz() == {"status": "ok"}
        assert await client.readyz() == {"status": "ready"}
        with pytest.raises(KalyTransportError, match="non-JSON"):
            await client.get_channel("bad_json")
        with pytest.raises(KalyHTTPStatusError) as exc_info:
            await client.get_channel("../escape")
        assert exc_info.value.status_code == 404
        assert exc_info.value.payload == {"detail": "Not found"}

    assert seen == [
        ("/healthz", None),
        ("/readyz", None),
        ("/v3/channels/bad_json", None),
        ("/v3/channels/..%2Fescape", None),
    ]
