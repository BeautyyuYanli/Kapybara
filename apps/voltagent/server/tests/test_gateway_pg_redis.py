"""Real PostgreSQL + Redis end-to-end integration tests for ``voltagent.gateway``.

Activated when ``VOLTAGENT_TEST_DATABASE_URL`` and ``VOLTAGENT_TEST_REDIS_URL``
are configured. Exercises:
- Complete ``/v3/*`` HTTP Control API (ResourceGroups, explicit null clearing,
  Channels, Kapy ``member_id`` & ``PATCH .../members`` promotion, repeated &
  comma-separated ``message_kinds``, shorthand ``deliver``, Threads, Machine
  mounts, Direct Machine API via real ``RedisMachineCommandDispatcher`` +
  orphan VM cleanup on mid-RPC RG retirement, ``keep-awake`` cancel/unsupported,
  retired/tombstoned pre-RPC guards, FTS search, ControlSignals + Redis nudges,
  Revocations, Stage 2 retire, Stage 3 Tombstones with
  ``LocalFsArtifactStore.purge_scope`` and tombstone fencing on ``cancel``/``withdraw``).
- Multiplexed ``WS /v3/stream`` over real local TCP sockets (upgrade auth
  ``4001``, binary frame ``1003``, true subscribe-before-replay lossless handoff,
  post-subscribe concurrent retire/tombstone re-check, live ``message_kinds`` and
  ``include_ephemeral=False`` filtering, ``cursor_expired`` for channels & threads,
  live mid-stream single-channel vs RG ``retired``, tombstoned-target subscribe
  rejection, synchronized ``unsubscribe``, ``abort_turn`` fan-out, deterministic
  ``slow_subscription`` isolation & ``4008 slow_consumer``, and ``1001`` drain).
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from fastapi import FastAPI
from sqlmodel import col, select
from starlette.websockets import WebSocket as StarletteWebSocket
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

import voltagent.gateway.stream as stream_mod
from voltagent.egress import EgressGate, MessageRouter
from voltagent.gateway import (
    MACHINE_RPC_REQUEST_QUEUE,
    WS_CLOSE_GOING_AWAY,
    WS_CLOSE_SLOW_CONSUMER,
    WS_CLOSE_UNAUTHORIZED,
    WS_CLOSE_UNSUPPORTED_DATA,
    GatewayDependencies,
    MachineRpcError,
    MachineRpcRequest,
    MachineRpcResponse,
    RedisMachineCommandDispatcher,
    machine_rpc_reply_key,
    register_gateway,
)
from voltagent.spi.standalone import LocalFsArtifactStore
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.models import (
    ChannelMessage,
    ControlSignal,
    InboxDelivery,
    Machine,
    ThreadEvent,
)
from voltagent.storage.redis import WAKE_CHANNEL, RedisClient, thread_control_key


async def _recv_json(ws: Any, *, max_wait_seconds: float = 3.0) -> dict[str, Any]:
    """Receive and decode one JSON WebSocket frame with a strict timeout."""
    async with asyncio.timeout(max_wait_seconds):
        raw = await ws.recv()
    return json.loads(raw)


async def _expect_ws_closed(ws: Any, *, max_wait_seconds: float = 3.0) -> int | None:
    """Drain until the server closes ``ws`` and return the received close code."""
    with pytest.raises(ConnectionClosed) as exc_info:
        async with asyncio.timeout(max_wait_seconds):
            while True:
                await ws.recv()
    return exc_info.value.rcvd.code if exc_info.value.rcvd is not None else None


class _RedisMessageCollector:
    """Event-driven collector for Redis Pub/Sub messages (zero polling sleeps)."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []
        self._changed = asyncio.Event()

    def append(self, item: tuple[str, dict[str, Any]]) -> None:
        self.messages.append(item)
        self._changed.set()

    async def wait_until(self, predicate: Any, *, max_wait_seconds: float = 2.0) -> None:
        """Await message arrivals until ``predicate(self.messages)`` holds."""
        async with asyncio.timeout(max_wait_seconds):
            while not predicate(self.messages):
                self._changed.clear()
                await self._changed.wait()


@asynccontextmanager
async def _collect_redis_messages(
    redis_client: RedisClient,
    topics: Sequence[str],
) -> AsyncGenerator[_RedisMessageCollector]:
    """Subscribe to ``topics`` and stream decoded JSON messages into an event-driven collector."""
    collector = _RedisMessageCollector()
    pubsub = redis_client.raw.pubsub()
    await pubsub.subscribe(*topics)

    async def _reader() -> None:
        async for msg in pubsub.listen():
            if msg.get("type") != "message":
                continue
            ch = msg["channel"]
            topic = ch.decode("utf-8") if isinstance(ch, bytes) else str(ch)
            data = msg["data"]
            text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
            collector.append((topic, json.loads(text)))

    task = asyncio.create_task(_reader())
    try:
        yield collector
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        with suppress(Exception):
            await pubsub.unsubscribe(*topics)
        with suppress(Exception):
            await pubsub.aclose()


@asynccontextmanager
async def _run_gateway_server(app: FastAPI) -> AsyncGenerator[str]:
    """Run ``app`` on a localhost ephemeral port inside the active pytest-asyncio loop."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started, "Uvicorn test server failed to start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        sock.close()


@asynccontextmanager
async def _simulated_machine_rpc_worker(
    redis_client: RedisClient,
) -> AsyncGenerator[list[MachineRpcRequest]]:
    """Background coroutine acting as a Worker consuming ``MACHINE_RPC_REQUEST_QUEUE``."""
    handled: list[MachineRpcRequest] = []
    files: dict[str, bytes] = {"/workspace/hello.txt": b"initial content"}
    stop = False
    create_seq = 0

    async def _loop() -> None:
        nonlocal create_seq
        while not stop:
            item = await redis_client.raw.blpop([MACHINE_RPC_REQUEST_QUEUE], timeout=0.1)  # type: ignore[misc]
            if item is None:
                continue
            _, raw = item
            req = MachineRpcRequest.from_json(raw)
            handled.append(req)
            reply_key = machine_rpc_reply_key(req.request_id)

            if req.method == "create_machine":
                create_seq += 1
                backend = req.payload["backend_type"]
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "machine_ref": (
                            f"{backend}://{req.payload['resource_group_id']}/c{create_seq}"
                        ),
                        "base_snapshot_id": req.payload.get("snapshot_ref"),
                    },
                )
            elif req.method == "exec_machine":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"exit_code": 0, "stdout": f"ran:{req.payload['cmd']}", "stderr": ""},
                )
            elif req.method == "keep_awake":
                supported = req.payload["backend_type"] != "local"
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"supported": supported},
                )
            elif req.method == "list_files":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"path": req.payload["path"], "entries": sorted(files.keys())},
                )
            elif req.method == "read_file":
                path = req.payload["path"]
                if path not in files:
                    resp = MachineRpcResponse(
                        request_id=req.request_id,
                        ok=False,
                        error=MachineRpcError(
                            status_code=404,
                            code="file_not_found",
                            message=f"{path} not found",
                        ),
                    )
                else:
                    resp = MachineRpcResponse(
                        request_id=req.request_id,
                        ok=True,
                        result={"path": path, "content": files[path].decode("utf-8")},
                    )
            elif req.method == "write_file":
                path = req.payload["path"]
                files[path] = req.payload["content"].encode("utf-8")
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"path": path, "bytes_written": len(files[path])},
                )
            elif req.method == "upload_file":
                path = req.payload["path"]
                raw_bytes = base64.b64decode(req.payload["content_b64"])
                files[path] = raw_bytes
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"path": path, "uploaded_bytes": len(raw_bytes)},
                )
            elif req.method == "download_file":
                path = req.payload["path"]
                if path not in files:
                    resp = MachineRpcResponse(
                        request_id=req.request_id,
                        ok=False,
                        error=MachineRpcError(
                            status_code=404,
                            code="file_not_found",
                            message=f"{path} not found",
                        ),
                    )
                else:
                    resp = MachineRpcResponse(
                        request_id=req.request_id,
                        ok=True,
                        result={
                            "content_b64": base64.b64encode(files[path]).decode("ascii"),
                            "content_type": "application/octet-stream",
                            "content_disposition": 'attachment; filename="download.bin"',
                        },
                    )
            elif req.method == "create_snapshot":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"snapshot_id": "snap_001", "label": req.payload.get("label")},
                )
            elif req.method == "delete_snapshot":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"snapshot_id": req.payload["snapshot_id"], "deleted": True},
                )
            elif req.method == "retire_machine":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"retired": True},
                )
            else:
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=False,
                    error=MachineRpcError(
                        status_code=400,
                        code="unknown_method",
                        message=req.method,
                    ),
                )

            await redis_client.raw.rpush(reply_key, resp.to_json())  # type: ignore[misc]
            await redis_client.raw.expire(reply_key, 30)

    await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)
    worker_task = asyncio.create_task(_loop())
    try:
        yield handled
    finally:
        stop = True
        worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await worker_task
        await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)


# ---------------------------------------------------------------------------
# 1. Full HTTP /v3/* Lifecycle (PG + Redis + Machine RPC + Artifacts + Governance)
# ---------------------------------------------------------------------------


async def test_gateway_http_full_v3_lifecycle_with_pg_and_redis(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    artifact_store = LocalFsArtifactStore(
        data_dir=tmp_path,
        base_url="http://testserver",
        signing_secret="integration-secret",
    )
    dispatcher = RedisMachineCommandDispatcher(redis_client, default_timeout_seconds=5.0)
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        machine_dispatcher=dispatcher,
        artifact_store=artifact_store,
        api_token="va-secret",
        max_keep_awake_seconds=600,
    )
    app = FastAPI()
    register_gateway(app, deps)

    headers = {"Authorization": "Bearer va-secret"}

    async with (
        _simulated_machine_rpc_worker(redis_client) as rpc_log,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
        ) as client,
    ):
        # 1. Health & Readyz (unauthenticated works too)
        assert (await client.get("/healthz")).status_code == 200
        rz = await client.get("/readyz")
        assert rz.status_code == 200
        assert rz.json()["status"] == "ready"
        assert (await client.get("/metrics")).status_code == 200

        # Unauthorized request fails 401.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as anon_client:
            assert (await anon_client.get("/v3/resource-groups/x")).status_code == 401
            assert (
                await anon_client.get(
                    "/v3/resource-groups/x", headers={"Authorization": "Bearer wrong"}
                )
            ).status_code == 401

        # 2. ResourceGroup CRUD & Credits (omitted preserve vs explicit null clear)
        rg_resp = await client.post(
            "/v3/resource-groups",
            json={"namespace": "ns_int", "auto_wake_credit_limit": 5},
        )
        assert rg_resp.status_code == 201
        rg_id = rg_resp.json()["resource_group_id"]
        assert rg_resp.json()["auto_wake_credits"] == 5

        assert (await client.get(f"/v3/resource-groups/{rg_id}")).status_code == 200

        cr_resp = await client.post(
            f"/v3/resource-groups/{rg_id}/credits",
            json={"auto_wake_credits": 3},
        )
        assert cr_resp.status_code == 200
        assert cr_resp.json()["auto_wake_credit_limit"] == 5
        assert cr_resp.json()["auto_wake_credits"] == 3

        # Explicit null clears auto_wake_credit_limit; restore afterwards.
        cr_null = await client.post(
            f"/v3/resource-groups/{rg_id}/credits",
            json={"auto_wake_credit_limit": None},
        )
        assert cr_null.status_code == 200
        assert cr_null.json()["auto_wake_credit_limit"] is None
        cr_restore = await client.post(
            f"/v3/resource-groups/{rg_id}/credits",
            json={"auto_wake_credit_limit": 5, "auto_wake_credits": 5},
        )
        assert cr_restore.status_code == 200
        assert cr_restore.json()["auto_wake_credit_limit"] == 5

        # 3. Direct Machine API via real Redis RPC
        m_resp = await client.post(
            f"/v3/resource-groups/{rg_id}/machines",
            json={
                "backend_type": "docker",
                "snapshot_ref": "snap_base",
                "keep_awake_seconds": 9999,
            },
        )
        assert m_resp.status_code == 201
        machine_id = m_resp.json()["machine_id"]
        assert m_resp.json()["base_snapshot_id"] == "snap_base"
        assert "power_state" not in m_resp.json()
        assert "machine_ref" not in m_resp.json()
        assert rpc_log[-1].payload["keep_awake_seconds"] == 600

        # Second machine (local backend) for testing keep-awake unsupported, mount 201, and retire.
        m_local_resp = await client.post(
            f"/v3/resource-groups/{rg_id}/machines",
            json={"backend_type": "local", "snapshot_ref": "snap_local"},
        )
        assert m_local_resp.status_code == 201
        local_machine_id = m_local_resp.json()["machine_id"]

        # Reject legacy existing_workspace_ref with 422.
        assert (
            await client.post(
                f"/v3/resource-groups/{rg_id}/machines",
                json={"backend_type": "docker", "existing_workspace_ref": "/old"},
            )
        ).status_code == 422

        # exec, keep-awake (positive clamp, 0 cancel, local unsupported)
        ex = await client.post(f"/v3/machines/{machine_id}/exec", json={"cmd": "uname -a"})
        assert ex.status_code == 200
        assert ex.json()["stdout"] == "ran:uname -a"

        ka = await client.post(
            f"/v3/machines/{machine_id}/keep-awake", json={"duration_seconds": 3600}
        )
        assert ka.status_code == 200
        assert ka.json()["supported"] is True
        assert ka.json()["duration_seconds"] == 600
        assert ka.json()["awake_until"] is not None

        # duration_seconds=0 clears awake_until in PG.
        ka_zero = await client.post(
            f"/v3/machines/{machine_id}/keep-awake", json={"duration_seconds": 0}
        )
        assert ka_zero.status_code == 200
        assert ka_zero.json()["supported"] is True
        assert ka_zero.json()["duration_seconds"] == 0
        assert ka_zero.json()["awake_until"] is None
        assert (await client.get(f"/v3/machines/{machine_id}")).json()["awake_until"] is None

        # local backend returns supported=False.
        ka_local = await client.post(
            f"/v3/machines/{local_machine_id}/keep-awake", json={"duration_seconds": 120}
        )
        assert ka_local.status_code == 200
        assert ka_local.json()["supported"] is False
        assert ka_local.json()["duration_seconds"] == 0

        # files list/read/write/upload/download & snapshots
        assert (
            await client.post(
                f"/v3/machines/{machine_id}/files/write",
                json={"path": "/workspace/note.txt", "content": "hello world"},
            )
        ).status_code == 200
        rd = await client.post(
            f"/v3/machines/{machine_id}/files/read", json={"path": "/workspace/note.txt"}
        )
        assert rd.json()["content"] == "hello world"

        ls_resp = await client.post(
            f"/v3/machines/{machine_id}/files/list", json={"path": "/workspace"}
        )
        assert "/workspace/note.txt" in ls_resp.json()["entries"]

        raw_bin = b"\x89PNG\x00\x01\xffbinary-data"
        up_resp = await client.post(
            f"/v3/machines/{machine_id}/files/upload",
            params={"path": "/workspace/img.png"},
            content=raw_bin,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert up_resp.status_code == 200
        assert up_resp.json()["uploaded_bytes"] == len(raw_bin)

        dl_resp = await client.post(
            f"/v3/machines/{machine_id}/files/download",
            json={"path": "/workspace/img.png"},
        )
        assert dl_resp.status_code == 200
        assert dl_resp.content == raw_bin
        assert dl_resp.headers["content-type"] == "application/octet-stream"
        assert 'filename="download.bin"' in dl_resp.headers["content-disposition"]

        snap = await client.post(
            f"/v3/machines/{machine_id}/snapshots", json={"label": "checkpoint-1"}
        )
        assert snap.status_code == 201
        assert snap.json()["snapshot_id"] == "snap_001"
        assert (await client.delete("/v3/snapshots/snap_001")).status_code == 200

        # 4. Thread creation, POST /threads/{id}/machines 201, and POST /machines/{id}/retire
        auto_th = await client.post(
            "/v3/threads",
            json={"namespace": "ns_auto", "channel_role": "member", "profile_id": "solo"},
        )
        assert auto_th.status_code == 201
        auto_ch_id = auto_th.json()["channel_id"]
        auto_ch = await client.get(f"/v3/channels/{auto_ch_id}")
        assert auto_ch.json()["default_responder"] == auto_th.json()["thread_id"]

        ch_resp = await client.post(
            "/v3/channels",
            json={
                "resource_group_id": rg_id,
                "dispatch_policy": "mention_only",
                "members": [{"actor_kind": "user", "actor_id": "u_alice", "role": "chat_user"}],
            },
        )
        assert ch_resp.status_code == 201
        ch_id = ch_resp.json()["channel_id"]

        th_resp = await client.post(
            "/v3/threads",
            json={
                "resource_group_id": rg_id,
                "channel_id": ch_id,
                "channel_role": "member",
                "profile_id": "coder",
                "machine_mounts": [
                    {
                        "machine_id": machine_id,
                        "alias": "default",
                        "is_default": True,
                        "is_execution_host": True,
                        "permissions": "rw",
                    }
                ],
            },
        )
        assert th_resp.status_code == 201
        th_id = th_resp.json()["thread_id"]
        assert len(th_resp.json()["machines"]) == 1
        assert th_resp.json()["machines"][0]["base_snapshot_id"] == "snap_base"

        # POST /v3/threads/{id}/machines 201 happy path with joined Machine metadata.
        mount_resp = await client.post(
            f"/v3/threads/{th_id}/machines",
            json={
                "machine_id": local_machine_id,
                "alias": "local_box",
                "is_default": False,
                "is_execution_host": False,
                "permissions": "ro",
            },
        )
        assert mount_resp.status_code == 201
        mount_data = mount_resp.json()
        assert mount_data["machine_id"] == local_machine_id
        assert mount_data["alias"] == "local_box"
        assert mount_data["permissions"] == "ro"
        assert mount_data["backend_type"] == "local"
        assert mount_data["base_snapshot_id"] == "snap_local"
        assert mount_data["status"] == "active"

        # GET /v3/resource-groups/{rg_id}/machines includes mounted_thread_ids.
        mlist = await client.get(f"/v3/resource-groups/{rg_id}/machines")
        by_mid = {m["machine_id"]: m for m in mlist.json()["machines"]}
        assert by_mid[machine_id]["mounted_thread_ids"] == [th_id]
        assert by_mid[local_machine_id]["mounted_thread_ids"] == [th_id]

        # POST /v3/machines/{id}/retire detaches mounts, dispatches RPC, and is idempotent.
        ret_local = await client.post(f"/v3/machines/{local_machine_id}/retire")
        assert ret_local.status_code == 200
        assert ret_local.json()["status"] == "retired"
        assert ret_local.json()["detached_thread_ids"] == [th_id]
        assert any(
            r.method == "retire_machine" and r.payload["machine_id"] == local_machine_id
            for r in rpc_log
        )
        # Repeat retire is idempotent.
        ret_local_again = await client.post(f"/v3/machines/{local_machine_id}/retire")
        assert ret_local_again.status_code == 200
        assert ret_local_again.json()["status"] == "retired"

        # Retired Machine pre-RPC guard returns 409 WITHOUT pushing any RPC!
        rpc_count_before_retired = len(rpc_log)
        exec_retired = await client.post(
            f"/v3/machines/{local_machine_id}/exec", json={"cmd": "should-not-run"}
        )
        assert exec_retired.status_code == 409
        assert exec_retired.json()["code"] == "invalid_state"
        assert len(rpc_log) == rpc_count_before_retired

        # PATCH channel: set default_responder preserving dispatch_policy, then clear with null.
        patched = await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": th_id})
        assert patched.status_code == 200
        assert patched.json()["dispatch_policy"] == "mention_only"
        assert patched.json()["default_responder"] == th_id

        cleared = await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": None})
        assert cleared.status_code == 200
        assert cleared.json()["dispatch_policy"] == "mention_only"
        assert cleared.json()["default_responder"] is None
        # Restore default_responder for delivery below.
        assert (
            await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": th_id})
        ).status_code == 200

        # Channel members: custom Pydantic v2 ValueError -> 422 validation_error (NEVER 500!).
        bad_member = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={"role": "chat_user"},
        )
        assert bad_member.status_code == 422
        assert bad_member.json()["code"] == "validation_error"

        # Create a real `direct` Thread on ch_id so we can verify PATCH `direct -> member`
        # promotion with Kapy's `member_id` wire shape, plus user `member_id` POST/DELETE!
        th_direct_resp = await client.post(
            "/v3/threads",
            json={
                "resource_group_id": rg_id,
                "channel_id": ch_id,
                "channel_role": "direct",
                "profile_id": "helper",
            },
        )
        assert th_direct_resp.status_code == 201
        th_direct_id = th_direct_resp.json()["thread_id"]

        # Omit `actor_kind` to exercise Kapy role-to-actor_kind inference (`member` -> `thread`)
        # and verify in-place promotion with zero duplicate member rows!
        patch_promote = await client.patch(
            f"/v3/channels/{ch_id}/members",
            json={"member_id": th_direct_id, "role": "member"},
        )
        assert patch_promote.status_code == 200
        assert patch_promote.json()["actor_kind"] == "thread"
        assert patch_promote.json()["actor_id"] == th_direct_id
        assert patch_promote.json()["role"] == "member"
        ch_after_promote = await client.get(f"/v3/channels/{ch_id}")
        matching_rows = [
            m for m in ch_after_promote.json()["members"] if m["actor_id"] == th_direct_id
        ]
        assert len(matching_rows) == 1
        assert matching_rows[0]["actor_kind"] == "thread"
        assert matching_rows[0]["role"] == "member"

        # POST / DELETE with Kapy's `member_id` (body, query, ambiguous 422, absent removed=False).
        post_kapy = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={"member_id": "u_kapy", "actor_kind": "user", "role": "observer"},
        )
        assert post_kapy.status_code == 200
        assert post_kapy.json()["actor_id"] == "u_kapy"
        assert post_kapy.json()["role"] == "observer"

        del_body = await client.request(
            "DELETE",
            f"/v3/channels/{ch_id}/members",
            json={"member_id": "u_kapy"},
        )
        assert del_body.status_code == 200
        assert del_body.json()["removed"] is True
        assert del_body.json()["actor_kind"] == "user"

        # DELETE absent member_id -> removed=False.
        del_absent = await client.delete(
            f"/v3/channels/{ch_id}/members",
            params={"member_id": "does_not_exist"},
        )
        assert del_absent.status_code == 200
        assert del_absent.json()["removed"] is False

        # Ambiguous member_id across two actor_kinds -> 422 without actor_kind.
        assert (
            await client.post(
                f"/v3/channels/{ch_id}/members",
                json={"actor_kind": "user", "actor_id": "shared_id", "role": "observer"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/v3/channels/{ch_id}/members",
                json={"actor_kind": "external", "actor_id": "shared_id", "role": "observer"},
            )
        ).status_code == 200
        del_ambig = await client.delete(
            f"/v3/channels/{ch_id}/members",
            params={"member_id": "shared_id"},
        )
        assert del_ambig.status_code == 422
        assert del_ambig.json()["code"] == "validation_error"

        assert (
            await client.delete(
                f"/v3/channels/{ch_id}/members",
                params={"actor_kind": "user", "actor_id": "shared_id"},
            )
        ).json()["removed"] is True
        assert (
            await client.delete(
                f"/v3/channels/{ch_id}/members",
                params={"actor_kind": "external", "actor_id": "shared_id"},
            )
        ).json()["removed"] is True

        # 5. Deliver (canonical + shorthand), list messages (comma, repeated, invalid 422), FTS
        dlv1 = await client.post(
            f"/v3/channels/{ch_id}/deliver",
            json={
                "from": {"kind": "user", "id": "u_alice", "display_name": "Alice"},
                "content": {"text": "quantum entanglement report"},
                "message_kind": "chat",
                "origin": "user",
                "input_id": "in_withdraw_me",
                "idempotency_key": "idem_http_1",
            },
        )
        assert dlv1.status_code == 200
        assert dlv1.json()["seq"] == 1
        assert dlv1.json()["woken_thread_ids"] == [th_id]

        dlv2 = await client.post(
            f"/v3/channels/{ch_id}/deliver",
            json={
                "from": {"kind": "thread", "id": th_id},
                "content": {"text": "secret quantum internal prompt"},
                "message_kind": "actor_signal",
                "origin": "automation",
            },
        )
        assert dlv2.status_code == 200
        assert dlv2.json()["seq"] == 2

        # Shorthand deliver shape ("from": "user:...", "content": "plain text").
        dlv3 = await client.post(
            f"/v3/channels/{ch_id}/deliver",
            json={
                "from": "user:u_alice",
                "content": "shorthand card note",
                "message_kind": "action_card",
            },
        )
        assert dlv3.status_code == 200
        assert dlv3.json()["seq"] == 3
        assert dlv3.json()["message"]["from"] == {"kind": "user", "id": "u_alice"}
        assert dlv3.json()["message"]["content"]["text"] == "shorthand card note"

        # GET /messages supports comma-separated AND repeated message_kinds, rejects invalid (422).
        msgs_comma = await client.get(
            f"/v3/channels/{ch_id}/messages", params={"message_kinds": "chat,action_card"}
        )
        assert [m["seq"] for m in msgs_comma.json()["messages"]] == [1, 3]

        msgs_repeated = await client.get(
            f"/v3/channels/{ch_id}/messages",
            params=[("message_kinds", "chat"), ("message_kinds", "action_card")],
        )
        assert [m["seq"] for m in msgs_repeated.json()["messages"]] == [1, 3]

        msgs_invalid = await client.get(
            f"/v3/channels/{ch_id}/messages", params={"message_kinds": "bogus_kind"}
        )
        assert msgs_invalid.status_code == 422
        assert msgs_invalid.json()["code"] == "validation_error"

        # Fail-closed FTS search: empty message_kinds or missing scope -> 403.
        assert (
            await client.post(
                "/v3/messages/search",
                json={"query": "quantum", "message_kinds": [], "channel_ids": [ch_id]},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v3/messages/search",
                json={"query": "quantum", "message_kinds": ["chat"]},
            )
        ).status_code == 403

        srch = await client.post(
            "/v3/messages/search",
            json={"query": "quantum", "message_kinds": ["chat"], "channel_ids": [ch_id]},
        )
        assert srch.status_code == 200
        assert [m["seq"] for m in srch.json()["messages"]] == [1]

        # Withdraw pending input_id.
        wd = await client.post(f"/v3/threads/{th_id}/withdraw", json={"input_id": "in_withdraw_me"})
        assert wd.status_code == 200
        assert wd.json()["withdrawn_count"] == 1

        # 6. Cancel / compact / rebuild-context / PendingActions + persisted ControlSignals + Redis
        ctrl_topic = thread_control_key(th_id)
        async with _collect_redis_messages(redis_client, (ctrl_topic, WAKE_CHANNEL)) as pub_msgs:
            c_resp = await client.post(
                f"/v3/threads/{th_id}/cancel", json={"mode": "cooperative", "reason": "stop_now"}
            )
            assert c_resp.status_code == 200
            comp_resp = await client.post(f"/v3/threads/{th_id}/compact")
            assert comp_resp.status_code == 200
            reb_resp = await client.post(f"/v3/threads/{th_id}/rebuild-context")
            assert reb_resp.status_code == 200

            async with pg_database.session() as session:
                claimed = await repositories.claim_pending_threads(
                    session, worker_id="wk_test", batch_size=5
                )
                token = next(t.fencing_token for t in claimed if t.thread_id == th_id)
                act_approve, _ = await repositories.create_or_get_pending_action(
                    session,
                    thread_id=th_id,
                    expected_token=token,
                    tool_name="deploy",
                    args_hash="h1",
                    validated_args={"env": "staging"},
                )
                act_cancel, _ = await repositories.create_or_get_pending_action(
                    session,
                    thread_id=th_id,
                    expected_token=token,
                    tool_name="delete_db",
                    args_hash="h2",
                    validated_args={"force": True},
                )
                await session.commit()

            th_detail = await client.get(f"/v3/threads/{th_id}")
            assert len(th_detail.json()["pending_actions"]) == 2

            # Wrong thread_id -> 404.
            assert (
                await client.post(
                    f"/v3/threads/{auto_th.json()['thread_id']}/actions/{act_approve.action_id}/approve"
                )
            ).status_code == 404

            app_resp = await client.post(
                f"/v3/threads/{th_id}/actions/{act_approve.action_id}/approve",
                json={"override_args": {"env": "prod"}, "answered_by": "u_alice"},
            )
            assert app_resp.status_code == 200
            assert app_resp.json()["status"] == "approved"
            assert app_resp.json()["override_args"] == {"env": "prod"}
            assert app_resp.json()["delivery_id"]

            # Re-approving already resolved action -> 409 invalid_state.
            assert (
                await client.post(f"/v3/threads/{th_id}/actions/{act_approve.action_id}/approve")
            ).status_code == 409

            can_resp = await client.post(
                f"/v3/threads/{th_id}/actions/{act_cancel.action_id}/cancel",
                json={"reason": "too_risky"},
            )
            assert can_resp.status_code == 200
            assert can_resp.json()["status"] == "cancelled"
            assert can_resp.json()["signal_id"]

            # Wait until all 5 control nudges and 3 wake nudges are observed on Redis.
            await pub_msgs.wait_until(
                lambda msgs: (
                    sum(1 for t, _ in msgs if t == ctrl_topic) >= 5
                    and sum(1 for t, _ in msgs if t == WAKE_CHANNEL) >= 3
                )
            )
            ctrl_types = [p.get("type") for t, p in pub_msgs.messages if t == ctrl_topic]
            assert ctrl_types == [
                "cancel",
                "compact",
                "rebuild_context",
                "action_resolved",
                "cancel",
            ]
            wake_reasons = [p.get("reason") for t, p in pub_msgs.messages if t == WAKE_CHANNEL]
            assert "compact" in wake_reasons and "rebuild_context" in wake_reasons

        # Verify persisted ControlSignal & InboxDelivery rows in a fresh DB session.
        async with pg_database.session() as session:
            sig_kinds = list(
                (
                    await session.execute(
                        select(col(ControlSignal.kind))
                        .where(col(ControlSignal.thread_id) == th_id)
                        .order_by(col(ControlSignal.created_at).asc())
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(sig_kinds) == ["cancel", "cancel", "compact", "rebuild_context"]

            inbox_items = (
                (
                    await session.execute(
                        select(InboxDelivery).where(
                            col(InboxDelivery.action_id) == act_approve.action_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(inbox_items) == 1
            assert inbox_items[0].priority == 100
            assert inbox_items[0].delivery_kind == "execute_approved_action"

        # 7. Upload an artifact under rg_id without Bearer auth, then trigger Stage 3 tombstone!
        issued = await artifact_store.issue_upload_url(
            namespace="ns_int",
            resource_group_id=rg_id,
            filename="secret.txt",
            mime="text/plain",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as anon_client:
            put_art = await anon_client.put(
                f"/v3/artifacts/blob/{issued['token']}",
                content=b"sensitive-data",
            )
        assert put_art.status_code == 201

        tomb_resp = await client.post(
            "/v3/tombstones",
            json={"scope_type": "resource_group", "scope_id": rg_id, "reason": "gdpr_delete"},
        )
        assert tomb_resp.status_code == 200
        assert tomb_resp.json()["retired_resource_group_ids"] == [rg_id]
        assert tomb_resp.json()["retired_machine_ids"] == [machine_id]
        assert tomb_resp.json()["artifacts_purged"] is True

        # Artifact physically purged immediately after PG commit!
        with pytest.raises(FileNotFoundError):
            artifact_store.read_blob(namespace="ns_int", artifact_uri=issued["artifact_uri"])

        # Machine MUST remain in PG with status='retired' and machine_ref intact for Worker GC!
        async with pg_database.session() as session:
            m_row = await session.get(Machine, machine_id)
            assert m_row is not None
            assert m_row.status == "retired"
            assert m_row.machine_ref.startswith("docker://")

        # Subsequent writes to tombstoned scope return HTTP 410 Gone (including cancel, withdraw,
        # and Machine pre-RPC guard with ZERO new RPC pushed)!
        after_tomb = await client.post(
            f"/v3/channels/{ch_id}/deliver",
            json={"from": {"kind": "user", "id": "u_alice"}, "content": {"text": "resurrect"}},
        )
        assert after_tomb.status_code == 410
        assert after_tomb.json()["code"] == "tombstoned"

        cancel_tomb = await client.post(f"/v3/threads/{th_id}/cancel")
        assert cancel_tomb.status_code == 410
        assert cancel_tomb.json()["code"] == "tombstoned"

        withdraw_tomb = await client.post(
            f"/v3/threads/{th_id}/withdraw", json={"input_id": "in_any"}
        )
        assert withdraw_tomb.status_code == 410
        assert withdraw_tomb.json()["code"] == "tombstoned"

        rpc_count_before_tomb = len(rpc_log)
        exec_tomb = await client.post(
            f"/v3/machines/{machine_id}/exec", json={"cmd": "blocked-by-tombstone"}
        )
        assert exec_tomb.status_code == 410
        assert exec_tomb.json()["code"] == "tombstoned"
        assert len(rpc_log) == rpc_count_before_tomb


async def test_machine_retire_tolerates_503_and_create_cleans_up_orphan_on_mid_rpc_retire(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify machine retire tolerates 503 AND ``create_machine`` retires orphan VMs on DB fail."""
    # Part A: UnconfiguredMachineCommandDispatcher (503) still lets POST /machines/{id}/retire pass.
    unconf_deps = GatewayDependencies(database=pg_database, redis=redis_client)
    unconf_app = FastAPI()
    register_gateway(unconf_app, unconf_deps)

    async with pg_database.session() as session:
        rg1 = await repositories.create_resource_group(session, namespace="ns_mret")
        ch1 = await repositories.create_channel(session, resource_group_id=rg1.resource_group_id)
        t1 = await repositories.create_thread(
            session, channel_id=ch1.channel_id, channel_role="member"
        )
        m1 = await repositories.create_machine(
            session,
            resource_group_id=rg1.resource_group_id,
            backend_type="docker",
            machine_ref="docker://keep-for-gc",
        )
        await repositories.mount_machine(
            session, thread_id=t1.thread_id, machine_id=m1.machine_id, alias="work"
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unconf_app),
        base_url="http://testserver",
    ) as client:
        r1 = await client.post(f"/v3/machines/{m1.machine_id}/retire")
        assert r1.status_code == 200
        assert r1.json()["status"] == "retired"
        assert r1.json()["detached_thread_ids"] == [t1.thread_id]
        # Repeat retire is idempotent.
        r2 = await client.post(f"/v3/machines/{m1.machine_id}/retire")
        assert r2.status_code == 200
        assert r2.json()["status"] == "retired"
        assert r2.json()["detached_thread_ids"] == []

    # Part B: RG retires mid-RPC during create_machine -> 409 AND best-effort retire_machine!
    retired_orphans: list[tuple[str, str, str]] = []

    class _MidRpcRetiringDispatcher(RedisMachineCommandDispatcher):
        async def create_machine(self, **kwargs: Any) -> dict[str, Any]:
            # Simulate a concurrent operator retiring the RG while the VM boots.
            async with pg_database.session() as s:
                await repositories.retire_resource_group(s, kwargs["resource_group_id"])
                await s.commit()
            return {"machine_ref": "docker://orphan-vm-99", "base_snapshot_id": "snap_x"}

        async def retire_machine(
            self,
            *,
            machine_id: str,
            machine_ref: str,
            backend_type: str,
        ) -> dict[str, Any]:
            retired_orphans.append((machine_id, machine_ref, backend_type))
            return {"retired": True}

    async with pg_database.session() as session:
        rg2 = await repositories.create_resource_group(session, namespace="ns_orphan")
        await session.commit()

    orphan_deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        machine_dispatcher=_MidRpcRetiringDispatcher(redis_client),
    )
    orphan_app = FastAPI()
    register_gateway(orphan_app, orphan_deps)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=orphan_app),
        base_url="http://testserver",
    ) as client:
        fail_create = await client.post(
            f"/v3/resource-groups/{rg2.resource_group_id}/machines",
            json={"backend_type": "docker"},
        )
        assert fail_create.status_code == 409
        assert retired_orphans == [("orphan", "docker://orphan-vm-99", "docker")]


async def test_stage2_retire_tolerates_unconfigured_machine_dispatcher(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Stage 2 retire succeeds even when MachineCommandDispatcher returns 503 (Worker GC cleans)."""
    deps = GatewayDependencies(database=pg_database, redis=redis_client)
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_retire")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        t = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        m = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="docker",
            machine_ref="docker://retire-me",
        )
        await repositories.mount_machine(
            session, thread_id=t.thread_id, machine_id=m.machine_id, alias="box"
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch.channel_id,
            message_kind="chat",
            from_kind="user",
            from_id="u_1",
            to_kind="channel",
            to_id=ch.channel_id,
            body_text="audit history",
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        ret = await client.post(f"/v3/resource-groups/{rg.resource_group_id}/retire")
        assert ret.status_code == 200
        assert ret.json()["status"] == "retired"
        assert ret.json()["retired_machine_ids"] == [m.machine_id]
        assert ret.json()["archived_channel_ids"] == [ch.channel_id]

        # Channel history remains readable (Stage 2 read-only audit retention).
        msgs = await client.get(f"/v3/channels/{ch.channel_id}/messages")
        assert msgs.status_code == 200
        assert len(msgs.json()["messages"]) == 1

        # New writes rejected with 409 channel_retired.
        write_after = await client.post(
            f"/v3/channels/{ch.channel_id}/deliver",
            json={"from": {"kind": "user", "id": "u_1"}, "content": {"text": "blocked"}},
        )
        assert write_after.status_code == 409
        assert write_after.json()["code"] == "channel_retired"


# ---------------------------------------------------------------------------
# 2. Multiplexed WS /v3/stream Integration (Real PG + Real Redis + Real TCP WS)
# ---------------------------------------------------------------------------


async def test_ws_stream_replay_live_dedup_revocation_isolation_and_drain(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        api_token="ws-token",
    )
    app = FastAPI()
    registry = register_gateway(app, deps)
    router_engine = MessageRouter(redis_client)
    gate = EgressGate(router=router_engine, redis=redis_client)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_ws")
        ch1 = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        ch2 = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        t1 = await repositories.create_thread(
            session, channel_id=ch1.channel_id, channel_role="member"
        )
        await repositories.enqueue_inbox_delivery(session, target_thread_id=t1.thread_id)
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_ws", batch_size=5)
        token = claimed[0].fencing_token

        await repositories.append_channel_message(
            session,
            channel_id=ch1.channel_id,
            message_kind="chat",
            from_kind="user",
            from_id="u_1",
            to_kind="channel",
            to_id=ch1.channel_id,
            body_text="msg 1",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch1.channel_id,
            message_kind="actor_signal",
            from_kind="thread",
            from_id=t1.thread_id,
            to_kind="channel",
            to_id=ch1.channel_id,
            body_text="internal 2",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch2.channel_id,
            message_kind="chat",
            from_kind="user",
            from_id="u_1",
            to_kind="channel",
            to_id=ch2.channel_id,
            body_text="ch2 msg 1",
        )
        await session.commit()

    async with _run_gateway_server(app) as base_url:
        ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
        auth_headers = {"Authorization": "Bearer ws-token"}

        # 1. Unauthorized WS upgrade (even with ?token= query param!) -> error + 4001.
        async with ws_connect(ws_url + "?token=ws-token") as bad_ws:
            err = await _recv_json(bad_ws)
            assert err["code"] == "unauthorized"
            assert await _expect_ws_closed(bad_ws) == WS_CLOSE_UNAUTHORIZED

        # 2. Binary frame -> unsupported_frame + 1003.
        async with ws_connect(ws_url, additional_headers=auth_headers) as bin_ws:
            await bin_ws.send(b"\x00\x01\x02")
            err = await _recv_json(bin_ws)
            assert err["code"] == "unsupported_frame"
            assert await _expect_ws_closed(bin_ws) == WS_CLOSE_UNSUPPORTED_DATA

        # 3. Multiplexed channel + sibling + resource_group + live message_kinds & ephemeral filter
        async with ws_connect(ws_url, additional_headers=auth_headers) as ws:
            await ws.send(json.dumps({"type": "ping", "ts": 12345}))
            assert await _recv_json(ws) == {"type": "pong", "ts": 12345}

            # Subscribe s_ch1 (object target, chat only, include_execution_steps=True)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch1",
                        "target": {"kind": "channel", "id": ch1.channel_id},
                        "after_seq": 0,
                        "message_kinds": ["chat"],
                        "include_ephemeral": True,
                        "include_execution_steps": True,
                    }
                )
            )
            r1 = await _recv_json(ws)
            r1_end = await _recv_json(ws)
            assert r1["type"] == "replay_event"
            assert r1["sub_id"] == "s_ch1"
            assert r1["seq"] == 1
            assert r1_end == {"type": "replay_end", "sub_id": "s_ch1", "last_seq": 1}

            # Subscribe s_ch1_no_eph (include_ephemeral=False, chat only)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch1_no_eph",
                        "target": f"channel:{ch1.channel_id}",
                        "after_seq": 1,
                        "message_kinds": ["chat"],
                        "include_ephemeral": False,
                    }
                )
            )
            assert await _recv_json(ws) == {
                "type": "replay_end",
                "sub_id": "s_ch1_no_eph",
                "last_seq": 1,
            }

            # Subscribe s_ch2 (compact "kind:id" target) on SAME multiplexed connection
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch2",
                        "target": f"channel:{ch2.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            r2 = await _recv_json(ws)
            r2_end = await _recv_json(ws)
            assert r2["sub_id"] == "s_ch2" and r2["seq"] == 1
            assert r2_end == {"type": "replay_end", "sub_id": "s_ch2", "last_seq": 1}

            # Subscribe s_rg (resource_group target -> per-channel watermarks, chat only!)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_rg",
                        "target": f"resource_group:{rg.resource_group_id}",
                        "after_seq": 0,
                        "message_kinds": ["chat"],
                    }
                )
            )
            rg_frames = [await _recv_json(ws) for _ in range(3)]
            assert rg_frames[-1]["type"] == "replay_end"
            assert rg_frames[-1]["last_seq_by_channel"] == {ch1.channel_id: 1, ch2.channel_id: 1}
            assert registry.active_subscriptions == 4

            # Duplicate live_event with seq <= watermark (seq=1) MUST be dropped silently!
            await redis_client.publish_channel_event(
                ch1.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch1.channel_id,
                    "seq": 1,
                    "message_kind": "chat",
                    "event": {"seq": 1},
                },
            )
            # Live actor_signal (seq=3) MUST be filtered out on s_ch1, s_ch1_no_eph, AND s_rg!
            async with httpx.AsyncClient(base_url=base_url, headers=auth_headers) as http:
                sig_dlv = await http.post(
                    f"/v3/channels/{ch1.channel_id}/deliver",
                    json={
                        "from": {"kind": "thread", "id": t1.thread_id},
                        "content": {"text": "internal signal filtered live"},
                        "message_kind": "actor_signal",
                        "origin": "automation",
                    },
                )
                assert sig_dlv.status_code == 200
                assert sig_dlv.json()["seq"] == 3

            # Ephemeral delta + execution_step + committed chat (seq=4) via EgressGate!
            await gate.emit_text_delta(ch1.channel_id, t1.thread_id, "turn_ws", "streaming...")
            async with pg_database.session() as session:
                await gate.emit_execution_step(
                    session,
                    channel_id=ch1.channel_id,
                    thread_id=t1.thread_id,
                    expected_token=token,
                    turn_id="turn_ws",
                    event_type="tool_call",
                    payload={"tool": "grep"},
                    auto_commit=True,
                )
                await gate.commit_chat_message(
                    session,
                    channel_id=ch1.channel_id,
                    thread_id=t1.thread_id,
                    turn_id="turn_ws",
                    content="committed reply",
                    expected_token=token,
                    auto_commit=True,
                )

            # Expected total = 6 frames:
            # - s_ch1: ephemeral_delta, execution_step, live_event(seq=4)
            # - s_ch1_no_eph: ONLY live_event(seq=4) (ephemeral_delta suppressed!)
            # - s_rg: ephemeral_delta, live_event(seq=4)
            # Neither s_ch1, s_ch1_no_eph, nor s_rg receives seq=3 (actor_signal)!
            got = [await _recv_json(ws) for _ in range(6)]

            s_ch1_frames = [f for f in got if f.get("sub_id") == "s_ch1"]
            assert [f["type"] for f in s_ch1_frames] == [
                "ephemeral_delta",
                "execution_step",
                "live_event",
            ]
            assert s_ch1_frames[2]["seq"] == 4
            assert s_ch1_frames[2]["turn_id"] == "turn_ws"

            s_no_eph_frames = [f for f in got if f.get("sub_id") == "s_ch1_no_eph"]
            assert [f["type"] for f in s_no_eph_frames] == ["live_event"]
            assert s_no_eph_frames[0]["seq"] == 4

            s_rg_frames = [f for f in got if f.get("sub_id") == "s_rg"]
            assert [f["type"] for f in s_rg_frames] == ["ephemeral_delta", "live_event"]
            assert s_rg_frames[1]["channel_id"] == ch1.channel_id
            assert s_rg_frames[1]["seq"] == 4

            # Revoke ONLY ch1 via HTTP POST /v3/revocations -> s_ch1, s_ch1_no_eph, s_rg
            # fail-closed with per-sub error `revoked`, while sibling s_ch2 stays alive!
            async with httpx.AsyncClient(base_url=base_url, headers=auth_headers) as http:
                rev = await http.post(
                    "/v3/revocations",
                    json={"channel_ids": [ch1.channel_id], "reason": "access_revoked"},
                )
                assert rev.status_code == 200

            rev_frames = [await _recv_json(ws) for _ in range(3)]
            assert all(f["type"] == "error" and f["code"] == "revoked" for f in rev_frames)
            assert {f["sub_id"] for f in rev_frames} == {"s_ch1", "s_ch1_no_eph", "s_rg"}

            # Verify sibling s_ch2 still receives live messages on the SAME WS connection!
            async with httpx.AsyncClient(base_url=base_url, headers=auth_headers) as http:
                await http.post(
                    f"/v3/channels/{ch2.channel_id}/deliver",
                    json={
                        "from": {"kind": "user", "id": "u_1"},
                        "content": {"text": "still alive on ch2"},
                    },
                )
            alive_frame = await _recv_json(ws)
            assert alive_frame["sub_id"] == "s_ch2"
            assert alive_frame["type"] == "live_event"
            assert alive_frame["seq"] == 2

            # Verify ControlSignal(kind="revocation_check") was persisted for t1.
            async with pg_database.session() as session:
                sigs = (
                    (
                        await session.execute(
                            select(ControlSignal).where(
                                col(ControlSignal.thread_id) == t1.thread_id,
                                col(ControlSignal.kind) == "revocation_check",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(sigs) == 1

            # Graceful rolling shutdown: close_all_going_away closes with 1001!
            drained = asyncio.Event()
            orig_unreg = registry.unregister_connection
            orig_sub_rem = registry.on_subscription_removed

            def _check_drained() -> None:
                if registry.active_connections == 0 and registry.active_subscriptions == 0:
                    drained.set()

            def _track_unreg(conn: Any) -> None:
                orig_unreg(conn)
                _check_drained()

            def _track_sub_rem() -> None:
                orig_sub_rem()
                _check_drained()

            registry.unregister_connection = _track_unreg  # type: ignore[method-assign]
            registry.on_subscription_removed = _track_sub_rem  # type: ignore[method-assign]
            closed_count = await registry.close_all_going_away()
            assert closed_count == 1
            assert await _expect_ws_closed(ws) == WS_CLOSE_GOING_AWAY

        _check_drained()
        async with asyncio.timeout(2.0):
            await drained.wait()
        assert registry.active_subscriptions == 0
        assert registry.active_connections == 0


async def test_ws_stream_subscribe_before_replay_handoff_and_post_subscribe_recheck(
    pg_database: Database,
    redis_client: RedisClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove lossless overlap dedup (no dup, no gap) AND post-subscribe retire/tombstone recheck."""
    deps = GatewayDependencies(database=pg_database, redis=redis_client)
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_handoff")
        ch_handoff = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        ch_race_arch = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        rg_tomb_race = await repositories.create_resource_group(session, namespace="ns_tomb_race")
        ch_race_tomb = await repositories.create_channel(
            session, resource_group_id=rg_tomb_race.resource_group_id
        )
        for idx in (1, 2):
            await repositories.append_channel_message(
                session,
                channel_id=ch_handoff.channel_id,
                message_kind="chat",
                from_kind="user",
                from_id="u_1",
                to_kind="channel",
                to_id=ch_handoff.channel_id,
                body_text=f"seed {idx}",
            )
        await session.commit()

    # Hook repositories.list_channel_messages to inject BOTH:
    # (a) overlapping live_event for seq=2 DURING replay (must be deduplicated), and
    # (b) concurrent seq=3 committed to PG + published to Redis right AFTER the replay
    #     SELECT returns seq=1..2 (must arrive as live_event after replay_end with zero gap!).
    orig_list = repositories.list_channel_messages
    handoff_injected = False

    async def _handoff_list(
        session: Any,
        channel_id: str,
        *,
        after_seq: int = 0,
        limit: int = 100,
        message_kinds: Any = None,
    ) -> list[ChannelMessage]:
        nonlocal handoff_injected
        rows = await orig_list(
            session,
            channel_id,
            after_seq=after_seq,
            limit=limit,
            message_kinds=message_kinds,
        )
        if channel_id == ch_handoff.channel_id and not handoff_injected:
            handoff_injected = True
            # (a) Overlapping seq=2 published on Redis while replay is in progress.
            await redis_client.publish_channel_event(
                ch_handoff.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch_handoff.channel_id,
                    "seq": 2,
                    "message_kind": "chat",
                    "event": {"seq": 2, "body_text": "seed 2"},
                },
            )
            # (b) Concurrent seq=3 committed AFTER replay SELECT snapshot and published to Redis.
            async with pg_database.session() as concurrent_session:
                appended3 = await repositories.append_channel_message(
                    concurrent_session,
                    channel_id=ch_handoff.channel_id,
                    message_kind="chat",
                    from_kind="user",
                    from_id="u_2",
                    to_kind="channel",
                    to_id=ch_handoff.channel_id,
                    body_text="concurrent 3",
                )
                await concurrent_session.commit()
            await redis_client.publish_channel_event(
                ch_handoff.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch_handoff.channel_id,
                    "seq": appended3.message.seq,
                    "message_kind": "chat",
                    "event": {"seq": appended3.message.seq, "body_text": "concurrent 3"},
                },
            )
        return rows

    monkeypatch.setattr(repositories, "list_channel_messages", _handoff_list)

    # Hook _open_pubsub_stream to trigger concurrent archive / tombstone right AFTER
    # Redis subscribe completes and right BEFORE _recheck_post_subscribe_status executes!
    orig_open_pubsub = stream_mod._open_pubsub_stream

    @asynccontextmanager
    async def _racing_open_pubsub(
        redis: RedisClient,
        topics: Sequence[str],
        *,
        queue_size: int,
        sub_id: str,
    ) -> AsyncGenerator[stream_mod._PubSubStream]:
        async with orig_open_pubsub(
            redis, topics, queue_size=queue_size, sub_id=sub_id
        ) as pubsub_stream:
            if sub_id == "s_race_arch":
                async with pg_database.session() as s:
                    await repositories.archive_channel(s, ch_race_arch.channel_id)
                    await s.commit()
            elif sub_id == "s_race_tomb":
                async with pg_database.session() as s:
                    await repositories.create_tombstone(
                        s,
                        scope_type="resource_group",
                        scope_id=rg_tomb_race.resource_group_id,
                        reason="mid_subscribe_tombstone",
                    )
                    await s.commit()
            yield pubsub_stream

    monkeypatch.setattr(stream_mod, "_open_pubsub_stream", _racing_open_pubsub)

    async with _run_gateway_server(app) as base_url:
        ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
        async with ws_connect(ws_url) as ws:
            # 1. Lossless subscribe-before-replay handoff: seq=1, seq=2, replay_end(2), live(3).
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_handoff",
                        "target": f"channel:{ch_handoff.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            frames = [await _recv_json(ws) for _ in range(4)]
            assert [(f["type"], f.get("seq", f.get("last_seq"))) for f in frames] == [
                ("replay_event", 1),
                ("replay_event", 2),
                ("replay_end", 2),
                ("live_event", 3),
            ]

            # 2. Concurrent archive in subscribe window -> replay_end + error(retired).
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_race_arch",
                        "target": f"channel:{ch_race_arch.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            arch_end = await _recv_json(ws)
            arch_err = await _recv_json(ws)
            assert arch_end == {"type": "replay_end", "sub_id": "s_race_arch", "last_seq": 0}
            assert arch_err["sub_id"] == "s_race_arch"
            assert arch_err["code"] == "retired"

            # 3. Concurrent tombstone in subscribe window -> immediate error(revoked), zero replay!
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_race_tomb",
                        "target": f"channel:{ch_race_tomb.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            tomb_err = await _recv_json(ws)
            assert tomb_err["sub_id"] == "s_race_tomb"
            assert tomb_err["type"] == "error"
            assert tomb_err["code"] == "revoked"


async def test_ws_stream_cursor_expired_live_retired_and_deterministic_4008(
    pg_database: Database,
    redis_client: RedisClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        ws_sub_queue_size=4,
        ws_conn_queue_size=128,
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_ws_edge")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        ch_arch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        th = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        await repositories.enqueue_inbox_delivery(session, target_thread_id=th.thread_id)
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_e", batch_size=5)
        token = claimed[0].fencing_token

        for idx in range(1, 5):
            await repositories.append_channel_message(
                session,
                channel_id=ch.channel_id,
                message_kind="chat",
                from_kind="user",
                from_id="u_1",
                to_kind="channel",
                to_id=ch.channel_id,
                body_text=f"m{idx}",
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token,
                event_type="tool_call",
                payload_json={"step": idx},
            )
        # Simulate cold-data pruning deleting seq 1..3 so MIN(seq) == 4 on both channel & thread.
        await session.execute(
            sa.delete(ChannelMessage).where(
                col(ChannelMessage.channel_id) == ch.channel_id,
                col(ChannelMessage.seq) < 4,
            )
        )
        await session.execute(
            sa.delete(ThreadEvent).where(
                col(ThreadEvent.thread_id) == th.thread_id,
                col(ThreadEvent.seq) < 4,
            )
        )
        await repositories.archive_channel(session, ch_arch.channel_id)

        # Second 2-channel RG for live mid-stream retired testing.
        rg_live = await repositories.create_resource_group(session, namespace="ns_ws_live_ret")
        ch_l1 = await repositories.create_channel(
            session, resource_group_id=rg_live.resource_group_id
        )
        ch_l2 = await repositories.create_channel(
            session, resource_group_id=rg_live.resource_group_id
        )
        await session.commit()

    async with _run_gateway_server(app) as base_url:
        ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
        async with ws_connect(ws_url) as ws:
            # 1. not_found
            await ws.send(
                json.dumps({"type": "subscribe", "sub_id": "s_nf", "target": "channel:missing"})
            )
            nf = await _recv_json(ws)
            assert nf["sub_id"] == "s_nf" and nf["code"] == "not_found"

            # 2. channel cursor_expired (after_seq=1, min_seq=4) vs valid boundary (after_seq=3)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_exp",
                        "target": f"channel:{ch.channel_id}",
                        "after_seq": 1,
                    }
                )
            )
            exp = await _recv_json(ws)
            assert exp["sub_id"] == "s_exp" and exp["code"] == "cursor_expired"

            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ok",
                        "target": f"channel:{ch.channel_id}",
                        "after_seq": 3,
                    }
                )
            )
            evt = await _recv_json(ws)
            end = await _recv_json(ws)
            assert evt["type"] == "replay_event" and evt["seq"] == 4
            assert end == {"type": "replay_end", "sub_id": "s_ok", "last_seq": 4}

            # 3. thread cursor_expired (after_seq=1, min_seq=4) vs valid boundary (after_seq=3)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_th_exp",
                        "target": f"thread:{th.thread_id}",
                        "after_seq": 1,
                    }
                )
            )
            th_exp = await _recv_json(ws)
            assert th_exp["sub_id"] == "s_th_exp" and th_exp["code"] == "cursor_expired"

            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_th_ok",
                        "target": f"thread:{th.thread_id}",
                        "after_seq": 3,
                    }
                )
            )
            th_evt = await _recv_json(ws)
            th_end = await _recv_json(ws)
            assert th_evt["type"] == "replay_event" and th_evt["seq"] == 4
            assert th_end == {"type": "replay_end", "sub_id": "s_th_ok", "last_seq": 4}

            # 4. Already-archived channel emits replay_end followed by error(code="retired").
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_arch",
                        "target": f"channel:{ch_arch.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            arch_end = await _recv_json(ws)
            arch_err = await _recv_json(ws)
            assert arch_end == {"type": "replay_end", "sub_id": "s_arch", "last_seq": 0}
            assert arch_err["sub_id"] == "s_arch" and arch_err["code"] == "retired"

            # 5. Live mid-stream retired: archiving ch_l1 retires s_ch_l1 while keeping s_rg_live
            #    alive for ch_l2; retiring rg_live then retires s_rg_live!
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch_l1",
                        "target": f"channel:{ch_l1.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            assert (await _recv_json(ws))["type"] == "replay_end"
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_rg_live",
                        "target": f"resource_group:{rg_live.resource_group_id}",
                        "after_seq": 0,
                    }
                )
            )
            assert (await _recv_json(ws))["type"] == "replay_end"

            async with httpx.AsyncClient(base_url=base_url) as http:
                assert (
                    await http.post(f"/v3/channels/{ch_l1.channel_id}/archive")
                ).status_code == 200
                ch_ret = await _recv_json(ws)
                assert ch_ret["sub_id"] == "s_ch_l1"
                assert ch_ret["type"] == "error"
                assert ch_ret["code"] == "retired"

                # s_rg_live MUST still be alive and receive ch_l2 live events!
                dlv_l2 = await http.post(
                    f"/v3/channels/{ch_l2.channel_id}/deliver",
                    json={"from": "user:u_1", "content": "ch2 stays alive"},
                )
                assert dlv_l2.status_code == 200
                rg_live_ev = await _recv_json(ws)
                assert rg_live_ev["sub_id"] == "s_rg_live"
                assert rg_live_ev["type"] == "live_event"
                assert rg_live_ev["channel_id"] == ch_l2.channel_id

                # Retiring the ResourceGroup terminates s_rg_live with error(code="retired")!
                assert (
                    await http.post(f"/v3/resource-groups/{rg_live.resource_group_id}/retire")
                ).status_code == 200
                rg_ret = await _recv_json(ws)
                assert rg_ret["sub_id"] == "s_rg_live"
                assert rg_ret["type"] == "error"
                assert rg_ret["code"] == "retired"

    # 6. Deterministic connection-wide slow_consumer (4008) over real TCP WS:
    #    Gate StarletteWebSocket.send_json so frame 1 stays in flight, frame 2 fills
    #    ws_conn_queue_size=1, and frame 3 deterministically triggers 4008 slow_consumer!
    send_gate = asyncio.Event()
    first_send_entered = asyncio.Event()
    orig_send_json = StarletteWebSocket.send_json

    async def _gated_send_json(self: StarletteWebSocket, data: Any, mode: str = "text") -> None:
        first_send_entered.set()
        await send_gate.wait()
        await orig_send_json(self, data, mode=mode)

    monkeypatch.setattr(StarletteWebSocket, "send_json", _gated_send_json)
    tiny_deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        ws_sub_queue_size=16,
        ws_conn_queue_size=1,
    )
    tiny_app = FastAPI()
    register_gateway(tiny_app, tiny_deps)
    try:
        async with _run_gateway_server(tiny_app) as tiny_url:
            tiny_ws_url = tiny_url.replace("http://", "ws://") + "/v3/stream"
            async with ws_connect(tiny_ws_url) as ws_slow:
                await ws_slow.send(json.dumps({"type": "ping", "ts": 1}))
                async with asyncio.timeout(2.0):
                    await first_send_entered.wait()
                # Frame 2 fills the single queue slot; Frame 3 overflows -> 4008!
                await ws_slow.send(json.dumps({"type": "ping", "ts": 2}))
                await ws_slow.send(json.dumps({"type": "ping", "ts": 3}))
                assert await _expect_ws_closed(ws_slow) == WS_CLOSE_SLOW_CONSUMER
    finally:
        send_gate.set()


async def test_ws_stream_per_sub_slow_subscription_does_not_drop_sibling(
    pg_database: Database,
    redis_client: RedisClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-subscription queue overflow deterministically emits ``slow_subscription`` cleanly."""
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        ws_sub_queue_size=2,
        ws_conn_queue_size=128,
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_slow_sub")
        ch_flood = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        ch_healthy = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_flood.channel_id,
            message_kind="chat",
            from_kind="user",
            from_id="u_1",
            to_kind="channel",
            to_id=ch_flood.channel_id,
            body_text="seed 1",
        )
        await session.commit()

    # Deterministic synchronization (zero sleeps): wrap _pump_pubsub_to_stream to signal
    # an asyncio.Event the instant s_flood's pump exits on overflow.
    overflow_event = asyncio.Event()
    orig_pump = stream_mod._pump_pubsub_to_stream
    orig_list = repositories.list_channel_messages

    async def _signal_pump(pubsub: Any, pubsub_stream: stream_mod._PubSubStream) -> None:
        try:
            await orig_pump(pubsub, pubsub_stream)
        finally:
            if pubsub_stream.overflowed:
                overflow_event.set()

    async def _flood_during_replay(
        session: Any,
        channel_id: str,
        *,
        after_seq: int = 0,
        limit: int = 100,
        message_kinds: Any = None,
    ) -> list[ChannelMessage]:
        if channel_id == ch_flood.channel_id:
            for n in range(5):
                await redis_client.publish_channel_event(
                    ch_flood.channel_id,
                    {
                        "type": "ephemeral_delta",
                        "channel_id": ch_flood.channel_id,
                        "thread_id": "th_1",
                        "turn_id": "turn_flood",
                        "part_index": n,
                        "delta": {"kind": "text_delta", "text": f"d{n}"},
                    },
                )
            async with asyncio.timeout(2.0):
                await overflow_event.wait()
        return await orig_list(
            session,
            channel_id,
            after_seq=after_seq,
            limit=limit,
            message_kinds=message_kinds,
        )

    monkeypatch.setattr(stream_mod, "_pump_pubsub_to_stream", _signal_pump)
    monkeypatch.setattr(repositories, "list_channel_messages", _flood_during_replay)

    async with _run_gateway_server(app) as base_url:
        ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
        async with ws_connect(ws_url) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_healthy",
                        "target": f"channel:{ch_healthy.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            assert await _recv_json(ws) == {
                "type": "replay_end",
                "sub_id": "s_healthy",
                "last_seq": 0,
            }

            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_flood",
                        "target": f"channel:{ch_flood.channel_id}",
                        "after_seq": 0,
                    }
                )
            )
            # Replay of seed 1 + replay_end + immediate slow_subscription error on s_flood.
            f1 = await _recv_json(ws)
            f2 = await _recv_json(ws)
            f3 = await _recv_json(ws)
            assert f1["sub_id"] == "s_flood" and f1["type"] == "replay_event"
            assert f2 == {"type": "replay_end", "sub_id": "s_flood", "last_seq": 1}
            assert f3["sub_id"] == "s_flood"
            assert f3["type"] == "error"
            assert f3["code"] == "slow_subscription"

            # Healthy sibling s_healthy STILL works on the same multiplexed WS connection!
            await redis_client.publish_channel_event(
                ch_healthy.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch_healthy.channel_id,
                    "seq": 1,
                    "message_kind": "chat",
                    "event": {"seq": 1, "message_kind": "chat"},
                },
            )
            live = await _recv_json(ws)
            assert live["sub_id"] == "s_healthy"
            assert live["type"] == "live_event"
            assert live["seq"] == 1


async def test_gateway_archive_exclusive_machines_deny_credits_cancel_and_ns_tombstone(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify archive exclusive-machine rules, action deny, mount 403, credits cancel, ns purge."""
    deps = GatewayDependencies(database=pg_database, redis=redis_client)
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg_a = await repositories.create_resource_group(session, namespace="ns_arch")
        rg_b = await repositories.create_resource_group(session, namespace="ns_arch")
        ch_a1 = await repositories.create_channel(session, resource_group_id=rg_a.resource_group_id)
        ch_a2 = await repositories.create_channel(session, resource_group_id=rg_a.resource_group_id)
        t_a1 = await repositories.create_thread(
            session, channel_id=ch_a1.channel_id, channel_role="member"
        )
        t_a2 = await repositories.create_thread(
            session, channel_id=ch_a2.channel_id, channel_role="member"
        )

        m_excl = await repositories.create_machine(
            session,
            resource_group_id=rg_a.resource_group_id,
            backend_type="docker",
            machine_ref="docker://excl",
        )
        m_shared = await repositories.create_machine(
            session,
            resource_group_id=rg_a.resource_group_id,
            backend_type="docker",
            machine_ref="docker://shared",
        )
        m_borrowed = await repositories.create_machine(
            session,
            resource_group_id=rg_b.resource_group_id,
            backend_type="docker",
            machine_ref="docker://borrowed",
            allow_cross_group_mount=True,
        )
        m_private_b = await repositories.create_machine(
            session,
            resource_group_id=rg_b.resource_group_id,
            backend_type="docker",
            machine_ref="docker://private_b",
            allow_cross_group_mount=False,
        )
        await repositories.mount_machine(
            session, thread_id=t_a1.thread_id, machine_id=m_excl.machine_id, alias="excl"
        )
        await repositories.mount_machine(
            session, thread_id=t_a1.thread_id, machine_id=m_shared.machine_id, alias="shared"
        )
        await repositories.mount_machine(
            session, thread_id=t_a2.thread_id, machine_id=m_shared.machine_id, alias="shared"
        )
        await repositories.mount_machine(
            session, thread_id=t_a1.thread_id, machine_id=m_borrowed.machine_id, alias="borrowed"
        )

        await repositories.enqueue_inbox_delivery(session, target_thread_id=t_a2.thread_id)
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_a", batch_size=5)
        tok_a2 = next(t.fencing_token for t in claimed if t.thread_id == t_a2.thread_id)
        await repositories.append_thread_event(
            session,
            thread_id=t_a2.thread_id,
            expected_token=tok_a2,
            event_type="turn_started",
            payload_json={"step": 1},
        )
        act_deny, _ = await repositories.create_or_get_pending_action(
            session,
            thread_id=t_a2.thread_id,
            expected_token=tok_a2,
            tool_name="rm_rf",
            args_hash="hd1",
            validated_args={"path": "/"},
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        bad_mount = await client.post(
            f"/v3/threads/{t_a2.thread_id}/machines",
            json={"machine_id": m_private_b.machine_id, "alias": "nope"},
        )
        assert bad_mount.status_code == 403
        assert bad_mount.json()["code"] == "cross_group_mount_forbidden"

        evts = await client.get(f"/v3/threads/{t_a2.thread_id}/events")
        assert evts.status_code == 200
        assert [e["event_type"] for e in evts.json()["events"]] == ["turn_started"]

        deny_resp = await client.post(
            f"/v3/threads/{t_a2.thread_id}/actions/{act_deny.action_id}/deny",
            json={"answered_by": "u_sec"},
        )
        assert deny_resp.status_code == 200
        assert deny_resp.json()["status"] == "denied"
        async with pg_database.session() as session:
            dlvs = (
                (
                    await session.execute(
                        select(InboxDelivery).where(
                            col(InboxDelivery.action_id) == act_deny.action_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(dlvs) == 1
            assert dlvs[0].delivery_kind == "action_denied"
            assert dlvs[0].priority == 100

        arch_ch = await client.post(
            f"/v3/channels/{ch_a1.channel_id}/archive",
            json={"retire_exclusive_machines": True},
        )
        assert arch_ch.status_code == 200
        assert arch_ch.json()["retired_machine_ids"] == [m_excl.machine_id]
        assert (await client.get(f"/v3/machines/{m_excl.machine_id}")).json()["status"] == "retired"
        assert (await client.get(f"/v3/machines/{m_shared.machine_id}")).json()[
            "status"
        ] == "active"
        assert (await client.get(f"/v3/machines/{m_borrowed.machine_id}")).json()[
            "status"
        ] == "active"

        # Credits cascade_cancel_running publishes a live Redis cancel nudge on thread_control_key!
        ctrl_topic = thread_control_key(t_a2.thread_id)
        async with _collect_redis_messages(redis_client, (ctrl_topic,)) as ctrl_msgs:
            cr = await client.post(
                f"/v3/resource-groups/{rg_a.resource_group_id}/credits",
                json={"auto_wake_paused": True, "cascade_cancel_running": True},
            )
            assert cr.status_code == 200
            assert cr.json()["cancelled_thread_ids"] == [t_a2.thread_id]
            await ctrl_msgs.wait_until(
                lambda msgs: any(
                    p.get("type") == "cancel" and p.get("reason") == "auto_wake_paused"
                    for _, p in msgs
                )
            )

        arch_th = await client.post(
            f"/v3/threads/{t_a2.thread_id}/archive",
            json={"cascade_channel": True, "retire_exclusive_machines": True},
        )
        assert arch_th.status_code == 200
        assert arch_th.json()["channel_archived"] is True
        assert arch_th.json()["retired_machine_ids"] == [m_shared.machine_id]

        unmount = await client.delete(
            f"/v3/threads/{t_a1.thread_id}/machines/{m_borrowed.machine_id}"
        )
        assert unmount.status_code == 200
        assert unmount.json()["removed"] is True

        ns_tomb = await client.post(
            "/v3/tombstones",
            json={"scope_type": "namespace", "scope_id": "ns_arch", "reason": "tenant_deleted"},
        )
        assert ns_tomb.status_code == 200
        assert set(ns_tomb.json()["retired_resource_group_ids"]) == {
            rg_a.resource_group_id,
            rg_b.resource_group_id,
        }
        assert (await client.get(f"/v3/machines/{m_borrowed.machine_id}")).json()[
            "status"
        ] == "retired"


async def test_ws_stream_thread_target_abort_unsubscribe_and_tombstoned_subscribe(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Exercise thread:<id> replay/live/abort, synced unsubscribe, and tombstoned subscribe."""
    deps = GatewayDependencies(database=pg_database, redis=redis_client)
    app = FastAPI()
    registry = register_gateway(app, deps)
    gate = EgressGate(router=MessageRouter(redis_client), redis=redis_client)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_th_ws")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        th = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        await repositories.enqueue_inbox_delivery(session, target_thread_id=th.thread_id)
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_t", batch_size=5)
        token = claimed[0].fencing_token
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="turn_started",
            turn_id="turn_t1",
        )
        await session.commit()

    async with _run_gateway_server(app) as base_url:
        ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
        async with ws_connect(ws_url) as ws:
            # Subscribe to thread:<id> and resource_group:<id> simultaneously.
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_th",
                        "target": f"thread:{th.thread_id}",
                        "after_seq": 0,
                        "include_ephemeral": True,
                    }
                )
            )
            r_ev = await _recv_json(ws)
            r_end = await _recv_json(ws)
            assert r_ev["type"] == "replay_event" and r_ev["seq"] == 1
            assert r_end == {"type": "replay_end", "sub_id": "s_th", "last_seq": 1}

            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_rg",
                        "target": {"kind": "resource_group", "id": rg.resource_group_id},
                        "after_seq": 0,
                    }
                )
            )
            assert (await _recv_json(ws))["type"] == "replay_end"
            assert registry.active_subscriptions == 2

            # Emit execution step -> thread subscription receives live_event seq=2.
            async with pg_database.session() as session:
                await gate.emit_execution_step(
                    session,
                    channel_id=ch.channel_id,
                    thread_id=th.thread_id,
                    expected_token=token,
                    turn_id="turn_t1",
                    event_type="tool_result",
                    payload={"ok": True},
                    auto_commit=True,
                )
            live_ev = await _recv_json(ws)
            assert live_ev["sub_id"] == "s_th"
            assert live_ev["type"] == "live_event"
            assert live_ev["seq"] == 2

            # Abort turn -> BOTH s_th and s_rg receive turn_aborted delta with exact reason!
            await gate.abort_turn(ch.channel_id, th.thread_id, "turn_t1", "user_abort")
            abort_frames = [await _recv_json(ws) for _ in range(2)]
            assert {f["sub_id"] for f in abort_frames} == {"s_th", "s_rg"}
            for frame in abort_frames:
                assert frame["type"] == "ephemeral_delta"
                assert frame["delta"] == {"kind": "turn_aborted", "reason": "user_abort"}

            # Unsubscribe s_th, synchronize via ping->pong, verify registry decrements and
            # subsequent thread events are NOT forwarded to s_th!
            await ws.send(json.dumps({"type": "unsubscribe", "sub_id": "s_th"}))
            await ws.send(json.dumps({"type": "ping", "ts": 777}))
            assert await _recv_json(ws) == {"type": "pong", "ts": 777}
            assert registry.active_subscriptions == 1

            async with pg_database.session() as session:
                await gate.emit_execution_step(
                    session,
                    channel_id=ch.channel_id,
                    thread_id=th.thread_id,
                    expected_token=token,
                    turn_id="turn_t2",
                    event_type="tool_call",
                    payload={"after": "unsubscribe"},
                    auto_commit=True,
                )
            await ws.send(json.dumps({"type": "ping", "ts": 778}))
            # Must receive pong directly without any leaked s_th live_event!
            assert await _recv_json(ws) == {"type": "pong", "ts": 778}

            # Namespace tombstone revokes active s_rg subscription with error(code="revoked").
            async with httpx.AsyncClient(base_url=base_url) as http:
                tomb = await http.post(
                    "/v3/tombstones",
                    json={"scope_type": "namespace", "scope_id": "ns_th_ws"},
                )
                assert tomb.status_code == 200
            rev = await _recv_json(ws)
            assert rev["sub_id"] == "s_rg"
            assert rev["type"] == "error"
            assert rev["code"] == "revoked"

            # Subscribing to already-tombstoned channel, thread, AND resource_group MUST
            # immediately return error(code="revoked") with ZERO replay frames!
            for sub_id, target in (
                ("s_tomb_ch", f"channel:{ch.channel_id}"),
                ("s_tomb_th", f"thread:{th.thread_id}"),
                ("s_tomb_rg", f"resource_group:{rg.resource_group_id}"),
            ):
                await ws.send(
                    json.dumps(
                        {
                            "type": "subscribe",
                            "sub_id": sub_id,
                            "target": target,
                            "after_seq": 0,
                        }
                    )
                )
                frame = await _recv_json(ws)
                assert frame["sub_id"] == sub_id
                assert frame["type"] == "error"
                assert frame["code"] == "revoked"
