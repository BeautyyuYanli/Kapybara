"""End-to-end API, Room routing, anti-loop, signed callbacks, and SSE tests for Kapy backend."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from kaly_client import KalyHTTPClient, KalySseClient, SseEvent

from kapy.app import create_app
from kapy.config import KapySettings
from kapy.storage import target_metadata


class _FakeKalySse(KalySseClient):
    def __init__(self, events: list[SseEvent]) -> None:
        super().__init__(base_url="http://kaly.test")
        self._events = events

    async def stream_thread(
        self,
        thread_id: str,
        *,
        after_seq: int = 0,
        include_deltas: bool = True,
        last_event_id: str | None = None,
    ) -> AsyncIterator[SseEvent]:
        del thread_id, after_seq, include_deltas, last_event_id
        for ev in self._events:
            yield ev
        await asyncio.sleep(0.05)


def _sign_callback(secret: str, raw_body: bytes, ts: int) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{ts}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    return f"v1={digest}"


@pytest.mark.asyncio
async def test_rooms_routing_antiloop_callbacks_admission_and_sse(tmp_db_url: str) -> None:
    kaly_calls: list[tuple[str, str, Any]] = []
    thread_counter = 0

    def _kaly_handler(req: httpx2.Request) -> httpx2.Response:
        nonlocal thread_counter
        body = json.loads(req.content) if req.content else None
        kaly_calls.append((req.method, req.url.path, body))
        if req.url.path == "/healthz":
            return httpx2.Response(200, json={"status": "ok"})
        if req.url.path == "/v3/backends":
            return httpx2.Response(200, json={"backends": [{"name": "local"}]})
        if req.url.path == "/v3/resource-groups" and req.method == "POST":
            return httpx2.Response(201, json={"resource_group_id": "rg_kaly_1", "status": "active"})
        if req.url.path == "/v3/threads" and req.method == "POST":
            thread_counter += 1
            return httpx2.Response(
                201, json={"thread_id": f"th_kaly_{thread_counter}", "status": "idle"}
            )
        if req.url.path.endswith("/inbox"):
            return httpx2.Response(201, json={"inbox_id": "inb_1", "inbox_seq": 1})
        if req.url.path.endswith("/retire"):
            return httpx2.Response(200, json={"status": "retired"})
        if req.url.path == "/v3/tombstones":
            return httpx2.Response(200, json={"created": True})
        return httpx2.Response(200, json={"ok": True})

    fake_http = httpx2.AsyncClient(
        base_url="http://kaly.test", transport=httpx2.MockTransport(_kaly_handler)
    )
    kaly_client = KalyHTTPClient(
        base_url="http://kaly.test", api_token="kaly-tok", client=fake_http
    )
    kaly_sse = _FakeKalySse(
        [
            SseEvent(
                event="delta",
                data={
                    "thread_id": "th_kaly_1",
                    "turn_id": "trn_1",
                    "step": 1,
                    "kind": "text",
                    "text": "working...",
                },
            )
        ]
    )

    settings = KapySettings(
        database_url=tmp_db_url,
        kaly_base_url="http://kaly.test",
        kaly_api_token="kaly-tok",  # type: ignore[arg-type]
        web_token="web-tok",  # type: ignore[arg-type]
        internal_token="int-tok",  # type: ignore[arg-type]
        callback_secret="cb-secret",  # type: ignore[arg-type]
    )
    app = create_app(settings, kaly_client=kaly_client, kaly_sse_client=kaly_sse)
    async with app.state.engine.begin() as conn:
        await conn.run_sync(target_metadata.create_all)

    web_headers = {"Authorization": "Bearer web-tok"}
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://kapy.test"
        ) as client:
            # 1. Health & auth guard
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 200
            assert (await client.get("/api/rooms")).status_code == 401
            assert (await client.get("/api/backends", headers=web_headers)).json() == {
                "backends": [{"name": "local"}]
            }

            # 2. Create provider, Tier-1 machine profile (rejects daemon_dial_json), and 2 agents
            prov = (
                await client.post(
                    "/api/providers",
                    json={"name": "OAI", "kind": "openai", "api_key_ref": "sk-test-key"},
                    headers=web_headers,
                )
            ).json()
            assert prov["has_api_key"] is True and prov["api_key_ref"] == "****"

            bad_mp = await client.post(
                "/api/machine-profiles",
                json={"name": "Bad", "backend": "local", "daemon_dial_json": {"mode": "none"}},
                headers=web_headers,
            )
            assert bad_mp.status_code == 422

            mp = (
                await client.post(
                    "/api/machine-profiles",
                    json={"name": "Local", "backend": "local"},
                    headers=web_headers,
                )
            ).json()
            a1 = (
                await client.post(
                    "/api/agents",
                    json={
                        "name": "Alpha",
                        "provider_id": prov["id"],
                        "model": "gpt-4o",
                        "machine_profile_id": mp["id"],
                    },
                    headers=web_headers,
                )
            ).json()
            a2 = (
                await client.post(
                    "/api/agents",
                    json={"name": "Beta", "provider_id": prov["id"], "model": "gpt-4o-mini"},
                    headers=web_headers,
                )
            ).json()

            # 3. Wake admission endpoint (/internal/kaly/wake-admission)
            assert (
                await client.post(
                    "/internal/kaly/wake-admission",
                    json={"resource_group_id": "rg_kaly_1", "thread_id": "th_kaly_1"},
                )
            ).status_code == 401
            adm = await client.post(
                "/internal/kaly/wake-admission",
                json={
                    "resource_group_id": "rg_kaly_1",
                    "thread_id": "th_kaly_1",
                    "profile_id": a1["id"],
                },
                headers={"X-Kaly-Admission-Token": "int-tok"},
            )
            assert adm.status_code == 200
            adm_data = adm.json()
            assert adm_data["config_hash"] == a1["active_snapshot_hash"]
            assert adm_data["ephemeral_credentials"]["api_key"] == "sk-test-key"
            assert "api_key" not in adm_data["runtime_config"]["provider"]

            # 4. Create Room with Alpha & Beta -> posts user message -> dispatches to Alpha
            room = (
                await client.post(
                    "/api/rooms",
                    json={
                        "title": "Design Room",
                        "max_hops": 2,
                        "agent_ids": [a1["id"], a2["id"]],
                    },
                    headers=web_headers,
                )
            ).json()
            room_id = room["room_id"]
            assert len(room["members"]) == 3  # You + Alpha + Beta

            posted = (
                await client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"body_text": "@Alpha please review"},
                    headers=web_headers,
                )
            ).json()
            assert posted["dispatched_thread_ids"] == ["th_kaly_1"]

            # 5. Signed Kaly callback: Alpha replies mentioning @Beta -> persists + wakes Beta!
            cb_body = json.dumps(
                {
                    "event_id": "evt_alpha_1",
                    "event_type": "reply_committed",
                    "thread_id": "th_kaly_1",
                    "payload": {
                        "source_id": f"room:{room_id}",
                        "text": "Looks good, @Beta can you test?",
                        "attachments": [],
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8")
            ts = int(time.time())
            sig = _sign_callback("cb-secret", cb_body, ts)
            cb_headers = {
                "Content-Type": "application/json",
                "X-Kaly-Event-Id": "evt_alpha_1",
                "X-Kaly-Timestamp": str(ts),
                "X-Kaly-Signature": sig,
            }
            # Bad signature fails closed with 401
            bad_cb = await client.post(
                "/internal/kaly/callbacks",
                content=cb_body,
                headers={**cb_headers, "X-Kaly-Signature": "v1=deadbeef"},
            )
            assert bad_cb.status_code == 401

            cb1 = (
                await client.post("/internal/kaly/callbacks", content=cb_body, headers=cb_headers)
            ).json()
            assert cb1["duplicate"] is False
            assert cb1["followup_thread_ids"] == ["th_kaly_2"]

            # Duplicate callback with same X-Kaly-Event-Id is idempotently ignored!
            cb_dup = (
                await client.post("/internal/kaly/callbacks", content=cb_body, headers=cb_headers)
            ).json()
            assert cb_dup["duplicate"] is True

            # Anti-loop max_hops=2 stops Beta's reply from re-waking Alpha!
            cb_beta_body = json.dumps(
                {
                    "event_id": "evt_beta_2",
                    "event_type": "reply_committed",
                    "thread_id": "th_kaly_2",
                    "payload": {
                        "source_id": f"room:{room_id}",
                        "text": "@Alpha tests pass!",
                        "attachments": [],
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8")
            cb_beta = (
                await client.post(
                    "/internal/kaly/callbacks",
                    content=cb_beta_body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Kaly-Event-Id": "evt_beta_2",
                        "X-Kaly-Timestamp": str(ts),
                        "X-Kaly-Signature": _sign_callback("cb-secret", cb_beta_body, ts),
                    },
                )
            ).json()
            assert cb_beta["followup_thread_ids"] == []

            # 6. Thread SSE passthrough works over standard text/event-stream
            sse_events: list[tuple[str, dict[str, Any]]] = []
            async with client.stream(
                "GET", "/api/threads/th_kaly_1/stream", headers=web_headers
            ) as stream_resp:
                assert stream_resp.status_code == 200
                cur_ev = ""
                async for line in stream_resp.aiter_lines():
                    if line.startswith("event: "):
                        cur_ev = line.removeprefix("event: ")
                    elif line.startswith("data: "):
                        sse_events.append((cur_ev, json.loads(line.removeprefix("data: "))))
                        break
            assert sse_events[0][0] == "delta"
            assert sse_events[0][1]["text"] == "working..."

            # 7. Archive -> Kaly retire; Delete -> Kaly tombstone
            archived = (
                await client.post(f"/api/rooms/{room_id}/archive", headers=web_headers)
            ).json()
            assert archived["status"] == "archived"
            deleted = (await client.delete(f"/api/rooms/{room_id}", headers=web_headers)).json()
            assert deleted["deleted"] is True
            assert any(p == "/v3/resource-groups/rg_kaly_1/retire" for _, p, _ in kaly_calls)
            assert any(p == "/v3/tombstones" for _, p, _ in kaly_calls)
    finally:
        await fake_http.aclose()
        await app.state.engine.dispose()
