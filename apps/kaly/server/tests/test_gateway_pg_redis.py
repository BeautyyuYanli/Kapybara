"""Real PostgreSQL + Redis end-to-end integration tests for ``kaly.gateway``.

Activated when ``KALY_TEST_DATABASE_URL`` and ``KALY_TEST_REDIS_URL``
are configured. Exercises:
- Complete ``/v3/*`` HTTP Control API (ResourceGroups, explicit null clearing,
  orthogonal M:N Channels & Threads, ``POST/DELETE .../members`` with ``auto_wake``,
  ``GET /resource-groups/{id}/{channels,threads}``, structured ``to`` & ``target_member``
  filtering, Member Plane ``POST /v3/member/channels/{id}/messages``, uniform write gating,
  Machine mounts, Direct Machine API via real ``RedisMachineCommandDispatcher`` + orphan VM
  cleanup on mid-RPC RG retirement, ``keep-awake`` cancel/unsupported, retired/tombstoned
  pre-RPC guards, FTS search, ControlSignals + Redis nudges, Revocations, Stage 2
  retire, Stage 3 Tombstones with ``LocalFsArtifactStore.purge_scope`` and tombstone
  fencing on ``cancel``/``withdraw``).
- Multiplexed ``WS /v3/stream`` over real local TCP sockets (upgrade auth
  ``4001``, binary frame ``1003``, true subscribe-before-replay lossless handoff,
  post-subscribe concurrent retire/tombstone re-check, ``include_ephemeral=False``
  filtering, ``cursor_expired`` for channels & threads, live mid-stream
  single-channel vs RG ``retired``, tombstoned-target subscribe rejection,
  synchronized ``unsubscribe``, ``abort_turn`` fan-out, deterministic
  ``slow_subscription`` isolation & ``4008 slow_consumer``, and ``1001`` drain).
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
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

import kaly.gateway.stream as stream_mod
from kaly.gateway import (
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
from kaly.loop._stream import emit_execution_step_committed
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.models import (
    ChannelMessage,
    ControlSignal,
    Machine,
    SwitchboardSource,
    ThreadEvent,
)
from kaly.storage.redis import WAKE_CHANNEL, RedisClient, thread_control_key

from .conftest import enqueue_test_thread_input, make_switchboard_stack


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
                resolved_source = req.payload.get("resolved_source") or {}
                base_snap_id = (
                    resolved_source.get("snapshot_id")
                    if resolved_source.get("kind") == "snapshot"
                    else None
                )
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "machine_ref": (
                            f"{backend}://{req.payload['resource_group_id']}/c{create_seq}"
                        ),
                        "base_snapshot_id": base_snap_id,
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
                    result={
                        "snapshot_id": req.payload.get("snapshot_id") or "snap_001",
                        "snapshot_ref": "artifact://snap_001",
                        "actual_fidelity": "filesystem_only",
                        "label": req.payload.get("label"),
                    },
                )
            elif req.method == "fork_machine":
                create_seq += 1
                backend = req.payload["source_backend_type"]
                target_rg = req.payload["target_resource_group_id"]
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "machine_ref": (
                            f"{backend}://{target_rg}/fork_{create_seq}"
                        ),
                        "actual_fidelity": "filesystem_only",
                    },
                )
            elif req.method == "list_backends":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "backends": [
                            {"backend": "local", "capabilities": {}},
                            {"backend": "docker", "capabilities": {}},
                        ]
                    },
                )
            elif req.method == "detach_machine":
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"detached": True},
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
                "keep_awake_seconds": 9999,
            },
        )
        assert m_resp.status_code == 201
        machine_id = m_resp.json()["machine_id"]
        assert m_resp.json()["ownership_mode"] == "managed"
        assert "capabilities" in m_resp.json()
        assert "power_state" not in m_resp.json()
        assert "machine_ref" not in m_resp.json()
        assert rpc_log[-1].payload["keep_awake_seconds"] == 600

        # Second machine (local backend) for testing keep-awake unsupported, mount 201, and retire.
        m_local_resp = await client.post(
            f"/v3/resource-groups/{rg_id}/machines",
            json={"backend_type": "local"},
        )
        assert m_local_resp.status_code == 201
        local_machine_id = m_local_resp.json()["machine_id"]

        # Reject legacy snapshot_ref / existing_workspace_ref / allow_cross_group_mount (422).
        for legacy_key, legacy_val in (
            ("existing_workspace_ref", "/old"),
            ("snapshot_ref", "snap_legacy"),
            ("allow_cross_group_mount", True),
        ):
            bad_mc = await client.post(
                f"/v3/resource-groups/{rg_id}/machines",
                json={"backend_type": "docker", legacy_key: legacy_val},
            )
            assert bad_mc.status_code == 422
            errs = bad_mc.json()["details"]["errors"]
            assert any(
                e.get("type") == "extra_forbidden" and list(e.get("loc", []))[-1] == legacy_key
                for e in errs
            ), errs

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
        snap_body = snap.json()
        snap_id = snap_body["snapshot_id"]
        assert snap_id.startswith("snap_")
        assert "snapshot_ref" not in snap_body

        # Derive a Machine from the logical Snapshot via unified source.
        m_from_snap = await client.post(
            f"/v3/resource-groups/{rg_id}/machines",
            json={
                "backend_type": "docker",
                "source": {"kind": "snapshot", "snapshot_id": snap_id},
            },
        )
        assert m_from_snap.status_code == 201
        assert m_from_snap.json()["base_snapshot_id"] == snap_id
        from_snap_id = m_from_snap.json()["machine_id"]
        ret_snap_mc = await client.post(f"/v3/machines/{from_snap_id}/retire", json={})
        assert ret_snap_mc.status_code == 200

        assert (await client.delete(f"/v3/snapshots/{snap_id}")).status_code == 200

        # 4. Orthogonal Channel & Thread creation, RG listings, POST /threads/{id}/machines 201
        missing_rg_th = await client.post(
            "/v3/threads",
            json={"profile_id": "solo"},
        )
        assert missing_rg_th.status_code == 422

        solo_th_resp = await client.post(
            "/v3/threads",
            json={"resource_group_id": rg_id, "profile_id": "solo"},
        )
        assert solo_th_resp.status_code == 201
        solo_th_id = solo_th_resp.json()["thread_id"]
        assert solo_th_resp.json()["channel_memberships"] == []

        ch_resp = await client.post(
            "/v3/channels",
            json={
                "resource_group_id": rg_id,
                "dispatch_policy": "targeted",
                "members": [
                    {"actor_kind": "user", "actor_id": "u_alice", "role": "member"},
                    {"actor_kind": "bot", "actor_id": "b_log", "role": "member"},
                ],
            },
        )
        assert ch_resp.status_code == 201
        ch_id = ch_resp.json()["channel_id"]

        th_resp = await client.post(
            "/v3/threads",
            json={
                "resource_group_id": rg_id,
                "profile_id": "coder",
                "channel_memberships": [
                    {"channel_id": ch_id, "role": "member", "auto_wake": True},
                ],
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
        assert th_resp.json()["machines"][0]["base_snapshot_id"] is None
        assert [m["channel_id"] for m in th_resp.json()["channel_memberships"]] == [ch_id]

        # GET /v3/resource-groups/{rg_id}/channels & /threads
        rg_chs = await client.get(f"/v3/resource-groups/{rg_id}/channels")
        assert rg_chs.status_code == 200
        assert [c["channel_id"] for c in rg_chs.json()["channels"]] == [ch_id]

        rg_ths = await client.get(f"/v3/resource-groups/{rg_id}/threads")
        assert rg_ths.status_code == 200
        assert {t["thread_id"] for t in rg_ths.json()["threads"]} == {solo_th_id, th_id}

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
        assert mount_data["base_snapshot_id"] is None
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

        # PATCH channel: set canonical default_responder preserving dispatch_policy, then clear.
        th_canon = f"thread:{th_id}"
        patched = await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": th_canon})
        assert patched.status_code == 200
        assert patched.json()["dispatch_policy"] == "targeted"
        assert patched.json()["default_responder"] == th_canon

        cleared = await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": None})
        assert cleared.status_code == 200
        assert cleared.json()["dispatch_policy"] == "targeted"
        assert cleared.json()["default_responder"] is None
        # Restore default_responder for delivery below.
        assert (
            await client.patch(f"/v3/channels/{ch_id}", json={"default_responder": th_canon})
        ).status_code == 200

        # Channel members: invalid role literal -> 422 validation_error.
        bad_member = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={"actor_kind": "user", "actor_id": "u_bad", "role": "chat_user"},
        )
        assert bad_member.status_code == 422
        assert bad_member.json()["code"] == "validation_error"

        # Upsert solo_th_id via POST /v3/channels/{id}/members (auto_wake toggle & role update).
        post_solo = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={
                "actor_kind": "thread",
                "actor_id": solo_th_id,
                "role": "member",
                "auto_wake": False,
            },
        )
        assert post_solo.status_code == 200
        assert post_solo.json()["actor_kind"] == "thread"
        assert post_solo.json()["actor_id"] == solo_th_id
        assert post_solo.json()["role"] == "member"
        assert post_solo.json()["auto_wake"] is False

        post_solo_wake = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={
                "actor_kind": "thread",
                "actor_id": solo_th_id,
                "role": "moderator",
                "auto_wake": True,
            },
        )
        assert post_solo_wake.status_code == 200
        assert post_solo_wake.json()["role"] == "moderator"
        assert post_solo_wake.json()["auto_wake"] is True

        ch_after_upsert = await client.get(f"/v3/channels/{ch_id}")
        matching_rows = [
            m for m in ch_after_upsert.json()["members"] if m["actor_id"] == solo_th_id
        ]
        assert len(matching_rows) == 1
        assert matching_rows[0]["actor_kind"] == "thread"
        assert matching_rows[0]["role"] == "moderator"
        assert matching_rows[0]["auto_wake"] is True

        # Remove solo_th_id before delivery tests below so only th_id is active.
        del_solo = await client.delete(
            f"/v3/channels/{ch_id}/members",
            params={"actor_kind": "thread", "actor_id": solo_th_id},
        )
        assert del_solo.status_code == 200
        assert del_solo.json()["removed"] is True

        # POST / DELETE with canonical (actor_kind, actor_id) query params.
        post_user = await client.post(
            f"/v3/channels/{ch_id}/members",
            json={"actor_kind": "user", "actor_id": "u_kapy", "role": "observer"},
        )
        assert post_user.status_code == 200
        assert post_user.json()["actor_id"] == "u_kapy"
        assert post_user.json()["role"] == "observer"

        # DELETE without required query params -> 422.
        del_missing_params = await client.delete(f"/v3/channels/{ch_id}/members")
        assert del_missing_params.status_code == 422

        del_user = await client.delete(
            f"/v3/channels/{ch_id}/members",
            params={"actor_kind": "user", "actor_id": "u_kapy"},
        )
        assert del_user.status_code == 200
        assert del_user.json()["removed"] is True
        assert del_user.json()["actor_kind"] == "user"

        # DELETE absent member -> removed=False.
        del_absent = await client.delete(
            f"/v3/channels/{ch_id}/members",
            params={"actor_kind": "user", "actor_id": "does_not_exist"},
        )
        assert del_absent.status_code == 200
        assert del_absent.json()["removed"] is False

        # Distinct actor_kinds sharing actor_id coexist and delete independently.
        assert (
            await client.post(
                f"/v3/channels/{ch_id}/members",
                json={"actor_kind": "user", "actor_id": "shared_id", "role": "observer"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/v3/channels/{ch_id}/members",
                json={"actor_kind": "external_actor", "actor_id": "shared_id", "role": "observer"},
            )
        ).status_code == 200
        assert (
            await client.delete(
                f"/v3/channels/{ch_id}/members",
                params={"actor_kind": "user", "actor_id": "shared_id"},
            )
        ).json()["removed"] is True
        assert (
            await client.delete(
                f"/v3/channels/{ch_id}/members",
                params={"actor_kind": "external_actor", "actor_id": "shared_id"},
            )
        ).json()["removed"] is True

        # 5. Removed Control Plane /deliver -> 404; Member Plane /messages commits cleanly.
        removed_dlv = await client.post(
            f"/v3/channels/{ch_id}/deliver",
            json={"content": "removed"},
        )
        assert removed_dlv.status_code == 404

        stranger_dlv = await client.post(
            f"/v3/member/channels/{ch_id}/messages",
            headers={"X-Kaly-Member": "user:stranger", "X-Kaly-Namespace": "ns_int"},
            json={"content": "unauthorized"},
        )
        assert stranger_dlv.status_code == 403
        assert stranger_dlv.json()["code"] == "channel_access_forbidden"

        # Impersonating an internal Thread via Member Plane is always forbidden (403).
        thread_imp = await client.post(
            f"/v3/member/channels/{ch_id}/messages",
            headers={"X-Kaly-Member": f"thread:{th_id}", "X-Kaly-Namespace": "ns_int"},
            json={"content": "impersonated"},
        )
        assert thread_imp.status_code == 403
        assert thread_imp.json()["code"] == "thread_impersonation_forbidden"

        dlv1 = await client.post(
            f"/v3/member/channels/{ch_id}/messages",
            headers={
                "X-Kaly-Member": "user:u_alice",
                "X-Kaly-Namespace": "ns_int",
                "X-Kaly-Display-Name": "Alice",
            },
            json={
                "to": [f"thread:{th_id}"],
                "content": {"text": "quantum entanglement report"},
                "idempotency_key": "idem_http_1",
            },
        )
        assert dlv1.status_code == 200
        assert dlv1.json()["seq"] == 1
        assert dlv1.json()["woken_members"] == [f"thread:{th_id}"]
        assert dlv1.json()["message"]["to"] == [f"thread:{th_id}"]
        dlv1_msg_id = dlv1.json()["message_id"]

        dlv2 = await client.post(
            f"/v3/member/channels/{ch_id}/messages",
            headers={"X-Kaly-Member": "bot:b_log", "X-Kaly-Namespace": "ns_int"},
            json={
                "content": {"text": "quantum observation log"},
                "reply_to": dlv1_msg_id,
            },
        )
        assert dlv2.status_code == 200
        assert dlv2.json()["seq"] == 2
        assert dlv2.json()["message"]["reply_to"] == dlv1_msg_id

        # Shorthand string content on Member Plane message commit.
        dlv3 = await client.post(
            f"/v3/member/channels/{ch_id}/messages",
            headers={"X-Kaly-Member": "user:u_alice", "X-Kaly-Namespace": "ns_int"},
            json={"content": "shorthand note"},
        )
        assert dlv3.status_code == 200
        assert dlv3.json()["seq"] == 3
        assert dlv3.json()["message"]["from"] == {"kind": "user", "id": "u_alice"}
        assert dlv3.json()["message"]["content"]["text"] == "shorthand note"

        # GET /messages supports target_member filtering (matches to_members OR woken_members).
        msgs_all = await client.get(f"/v3/channels/{ch_id}/messages")
        assert [m["seq"] for m in msgs_all.json()["messages"]] == [1, 2, 3]

        msgs_targeted = await client.get(
            f"/v3/channels/{ch_id}/messages",
            params={"target_member": f"thread:{th_id}"},
        )
        # seq 1 targeted th_id via `to`; seq 3 woke default_responder th_id!
        assert [m["seq"] for m in msgs_targeted.json()["messages"]] == [1, 3]

        msgs_unmatched = await client.get(
            f"/v3/channels/{ch_id}/messages", params={"target_member": "user:nobody"}
        )
        assert msgs_unmatched.status_code == 200
        assert msgs_unmatched.json()["messages"] == []

        # Fail-closed FTS search: missing scope -> 403; scoped + target_member filter -> 200.
        assert (
            await client.post(
                "/v3/messages/search",
                json={"query": "quantum"},
            )
        ).status_code == 403

        srch_all = await client.post(
            "/v3/messages/search",
            json={"query": "quantum", "channel_ids": [ch_id]},
        )
        assert srch_all.status_code == 200
        assert {m["seq"] for m in srch_all.json()["messages"]} == {1, 2}

        srch_targeted = await client.post(
            "/v3/messages/search",
            json={
                "query": "quantum",
                "channel_ids": [ch_id],
                "target_member": f"thread:{th_id}",
            },
        )
        assert srch_targeted.status_code == 200
        assert [m["seq"] for m in srch_targeted.json()["messages"]] == [1]

        # Withdraw pending delivery by message_id.
        wd = await client.post(f"/v3/threads/{th_id}/withdraw", json={"message_id": dlv1_msg_id})
        assert wd.status_code == 200
        assert wd.json()["withdrawn_count"] == 1

        # 6. Cancel / compact / rebuild-context + persisted ControlSignals + Redis
        th_detail = await client.get(f"/v3/threads/{th_id}")
        assert th_detail.status_code == 200
        assert "pending_actions" not in th_detail.json()
        assert "addressing_mode" not in th_detail.json()
        assert [m["channel_id"] for m in th_detail.json()["channel_memberships"]] == [ch_id]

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

            # Wait until all 3 control nudges and 2 wake nudges are observed on Redis.
            await pub_msgs.wait_until(
                lambda msgs: (
                    sum(1 for t, _ in msgs if t == ctrl_topic) >= 3
                    and sum(1 for t, _ in msgs if t == WAKE_CHANNEL) >= 2
                )
            )
            ctrl_types = [p.get("type") for t, p in pub_msgs.messages if t == ctrl_topic]
            assert ctrl_types == [
                "cancel",
                "compact",
                "rebuild_context",
            ]
            wake_reasons = [p.get("reason") for t, p in pub_msgs.messages if t == WAKE_CHANNEL]
            assert "compact" in wake_reasons and "rebuild_context" in wake_reasons

        # Verify persisted ControlSignal rows in a fresh DB session.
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
            assert sorted(sig_kinds) == ["cancel", "compact", "rebuild_context"]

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
            f"/v3/member/channels/{ch_id}/messages",
            headers={"X-Kaly-Member": "user:u_alice", "X-Kaly-Namespace": "ns_int"},
            json={"content": {"text": "resurrect"}},
        )
        assert after_tomb.status_code == 410
        assert after_tomb.json()["code"] == "tombstoned"

        cancel_tomb = await client.post(f"/v3/threads/{th_id}/cancel")
        assert cancel_tomb.status_code == 410
        assert cancel_tomb.json()["code"] == "tombstoned"

        withdraw_tomb = await client.post(
            f"/v3/threads/{th_id}/withdraw", json={"message_id": "msg_any"}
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
            session,
            resource_group_id=rg1.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch1.channel_id)],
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
            ownership_mode: str = "managed",
        ) -> dict[str, Any]:
            del ownership_mode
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
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        t = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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
            from_kind="user",
            from_id="u_1",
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
            f"/v3/member/channels/{ch.channel_id}/messages",
            headers={"X-Kaly-Member": "user:u_1", "X-Kaly-Namespace": "ns_retire"},
            json={"content": {"text": "blocked"}},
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
    gate = make_switchboard_stack(redis_client).egress_gate

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_ws")
        ch1 = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        ch2 = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        t1 = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch1.channel_id)],
        )
        m1 = await repositories.append_channel_message(
            session,
            channel_id=ch1.channel_id,
            from_kind="user",
            from_id="u_1",
            body_text="msg 1",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch1.channel_id,
            from_kind="thread",
            from_id=t1.thread_id,
            body_text="msg 2",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch2.channel_id,
            from_kind="user",
            from_id="u_1",
            body_text="ch2 msg 1",
        )
        await enqueue_test_thread_input(
            session,
            thread_id=t1.thread_id,
            channel_id=ch1.channel_id,
            channel_message_id=m1.message.message_id,
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_ws", batch_size=5)
        token = claimed[0].fencing_token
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

        # 3. Multiplexed channel + sibling + resource_group + ephemeral filter
        async with ws_connect(ws_url, additional_headers=auth_headers) as ws:
            await ws.send(json.dumps({"type": "ping", "ts": 12345}))
            assert await _recv_json(ws) == {"type": "pong", "ts": 12345}

            # Subscribe s_ch1 (object target, include_execution_steps=True)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch1",
                        "target": {"kind": "channel", "id": ch1.channel_id},
                        "after_seq": 0,
                        "include_ephemeral": True,
                        "include_execution_steps": True,
                    }
                )
            )
            r1 = await _recv_json(ws)
            r1b = await _recv_json(ws)
            r1_end = await _recv_json(ws)
            assert r1["type"] == "replay_event" and r1["sub_id"] == "s_ch1" and r1["seq"] == 1
            assert r1b["type"] == "replay_event" and r1b["sub_id"] == "s_ch1" and r1b["seq"] == 2
            assert r1_end == {"type": "replay_end", "sub_id": "s_ch1", "last_seq": 2}

            # Subscribe s_ch1_no_eph (include_ephemeral=False)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_ch1_no_eph",
                        "target": f"channel:{ch1.channel_id}",
                        "after_seq": 2,
                        "include_ephemeral": False,
                    }
                )
            )
            assert await _recv_json(ws) == {
                "type": "replay_end",
                "sub_id": "s_ch1_no_eph",
                "last_seq": 2,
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

            # Subscribe s_rg (resource_group target -> per-channel watermarks)
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "sub_id": "s_rg",
                        "target": f"resource_group:{rg.resource_group_id}",
                        "after_seq": 0,
                    }
                )
            )
            rg_frames = [await _recv_json(ws) for _ in range(4)]
            assert rg_frames[-1]["type"] == "replay_end"
            assert rg_frames[-1]["last_seq_by_channel"] == {ch1.channel_id: 2, ch2.channel_id: 1}
            assert registry.active_subscriptions == 4

            # Duplicate live_event with seq <= watermark (seq=2) MUST be dropped silently!
            await redis_client.publish_channel_event(
                ch1.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch1.channel_id,
                    "seq": 2,
                    "event": {"seq": 2},
                },
            )

            # Ephemeral delta + execution_step + committed message via SwitchboardEgressGate!
            ep1 = f"thread:{t1.thread_id}"
            async with pg_database.session() as session:
                ch1_src = await session.get(SwitchboardSource, (ep1, f"channel:{ch1.channel_id}"))
                assert ch1_src is not None
            await gate.emit_text_delta(ep1, ch1_src, "turn_ws", "streaming...")
            await emit_execution_step_committed(
                database=pg_database,
                egress_gate=gate,
                endpoint_id=ep1,
                thread_id=t1.thread_id,
                fencing_token=token,
                turn_id="turn_ws",
                event_type="tool_call",
                payload={"tool": "grep"},
                origin_source=ch1_src,
            )
            async with pg_database.session() as session:
                await gate.commit_chat_message(
                    session,
                    endpoint_id=ep1,
                    source_id=f"channel:{ch1.channel_id}",
                    stream_id="turn_ws",
                    content="committed reply",
                    expected_fencing_token=token,
                    auto_commit=True,
                )

            # Expected total = 6 frames:
            # - s_ch1: ephemeral_delta, execution_step, live_event(seq=3)
            # - s_ch1_no_eph: ONLY live_event(seq=3) (ephemeral_delta suppressed!)
            # - s_rg: ephemeral_delta, live_event(seq=3)
            got = [await _recv_json(ws) for _ in range(6)]

            s_ch1_frames = [f for f in got if f.get("sub_id") == "s_ch1"]
            assert [f["type"] for f in s_ch1_frames] == [
                "ephemeral_delta",
                "execution_step",
                "live_event",
            ]
            assert s_ch1_frames[0]["stream_id"] == "turn_ws"
            assert s_ch1_frames[0]["from"] == {"kind": "thread", "id": t1.thread_id}
            assert "turn_id" not in s_ch1_frames[0]
            assert s_ch1_frames[2]["seq"] == 3
            assert s_ch1_frames[2]["event"]["stream_id"] == "turn_ws"
            assert "turn_id" not in s_ch1_frames[2]

            s_no_eph_frames = [f for f in got if f.get("sub_id") == "s_ch1_no_eph"]
            assert [f["type"] for f in s_no_eph_frames] == ["live_event"]
            assert s_no_eph_frames[0]["seq"] == 3

            s_rg_frames = [f for f in got if f.get("sub_id") == "s_rg"]
            assert [f["type"] for f in s_rg_frames] == ["ephemeral_delta", "live_event"]
            assert s_rg_frames[1]["channel_id"] == ch1.channel_id
            assert s_rg_frames[1]["seq"] == 3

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
                dlv_ch2 = await http.post(
                    f"/v3/member/channels/{ch2.channel_id}/messages",
                    headers={"X-Kaly-Member": "user:u_1", "X-Kaly-Namespace": "ns_ws"},
                    json={"content": {"text": "still alive on ch2"}},
                )
                assert dlv_ch2.status_code == 200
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
                from_kind="user",
                from_id="u_1",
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
        target_member: str | None = None,
        woken_member: str | None = None,
    ) -> list[ChannelMessage]:
        nonlocal handoff_injected
        rows = await orig_list(
            session,
            channel_id,
            after_seq=after_seq,
            limit=limit,
            target_member=target_member,
            woken_member=woken_member,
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
                    "event": {"seq": 2, "body_text": "seed 2"},
                },
            )
            # (b) Concurrent seq=3 committed AFTER replay SELECT snapshot and published to Redis.
            async with pg_database.session() as concurrent_session:
                appended3 = await repositories.append_channel_message(
                    concurrent_session,
                    channel_id=ch_handoff.channel_id,
                    from_kind="user",
                    from_id="u_2",
                    body_text="concurrent 3",
                )
                await concurrent_session.commit()
            await redis_client.publish_channel_event(
                ch_handoff.channel_id,
                {
                    "type": "live_event",
                    "channel_id": ch_handoff.channel_id,
                    "seq": appended3.message.seq,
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
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        ch_arch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        appended_msgs = []
        for idx in range(1, 5):
            appended_msgs.append(
                await repositories.append_channel_message(
                    session,
                    channel_id=ch.channel_id,
                    from_kind="user",
                    from_id="u_1",
                    body_text=f"m{idx}",
                )
            )
        await enqueue_test_thread_input(
            session,
            thread_id=th.thread_id,
            channel_id=ch.channel_id,
            channel_message_id=appended_msgs[0].message.message_id,
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_e", batch_size=5)
        token = claimed[0].fencing_token

        for idx in range(1, 5):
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
            session,
            resource_group_id=rg_live.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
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
                    f"/v3/member/channels/{ch_l2.channel_id}/messages",
                    headers={"X-Kaly-Member": "user:u_1", "X-Kaly-Namespace": "ns_ws_live_ret"},
                    json={"content": "ch2 stays alive"},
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
            from_kind="user",
            from_id="u_1",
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
        target_member: str | None = None,
        woken_member: str | None = None,
    ) -> list[ChannelMessage]:
        if channel_id == ch_flood.channel_id:
            for n in range(5):
                await redis_client.publish_channel_event(
                    ch_flood.channel_id,
                    {
                        "type": "ephemeral_delta",
                        "channel_id": ch_flood.channel_id,
                        "from": {"kind": "thread", "id": "th_1"},
                        "stream_id": "turn_flood",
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
            target_member=target_member,
            woken_member=woken_member,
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
                    "event": {"seq": 1},
                },
            )
            live = await _recv_json(ws)
            assert live["sub_id"] == "s_healthy"
            assert live["type"] == "live_event"
            assert live["seq"] == 1


async def test_gateway_archive_exclusive_machines_ns_boundary_credits_cancel_and_ns_tombstone(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify orthogonal archive, exclusive-machine retirement, ns boundary, credits, ns purge."""
    deps = GatewayDependencies(database=pg_database, redis=redis_client)
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg_a = await repositories.create_resource_group(session, namespace="ns_arch")
        rg_b = await repositories.create_resource_group(session, namespace="ns_arch")
        rg_other = await repositories.create_resource_group(session, namespace="ns_other")
        ch_a1 = await repositories.create_channel(session, resource_group_id=rg_a.resource_group_id)
        ch_a2 = await repositories.create_channel(session, resource_group_id=rg_a.resource_group_id)
        t_a1 = await repositories.create_thread(
            session,
            resource_group_id=rg_a.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch_a1.channel_id)],
        )
        t_a2 = await repositories.create_thread(
            session,
            resource_group_id=rg_a.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch_a2.channel_id)],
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
        )
        m_other_ns = await repositories.create_machine(
            session,
            resource_group_id=rg_other.resource_group_id,
            backend_type="docker",
            machine_ref="docker://other_ns",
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

        seed_a2 = await repositories.append_channel_message(
            session,
            channel_id=ch_a2.channel_id,
            from_kind="user",
            from_id="u_1",
            body_text="seed a2",
        )
        await enqueue_test_thread_input(
            session,
            thread_id=t_a2.thread_id,
            channel_id=ch_a2.channel_id,
            channel_message_id=seed_a2.message.message_id,
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_a", batch_size=5)
        tok_a2 = next(t.fencing_token for t in claimed if t.thread_id == t_a2.thread_id)
        await repositories.append_thread_event(
            session,
            thread_id=t_a2.thread_id,
            expected_token=tok_a2,
            event_type="turn_started",
            payload_json={"step": 1},
        )
        await repositories.append_thread_event(
            session,
            thread_id=t_a2.thread_id,
            expected_token=tok_a2,
            event_type="input_ingested",
            payload_json={"text": "hello"},
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Same-namespace cross-RG mount succeeds freely (RG is lifecycle/credits, not permissions).
        ok_cross_rg_mount = await client.post(
            f"/v3/threads/{t_a1.thread_id}/machines",
            json={"machine_id": m_borrowed.machine_id, "alias": "borrowed"},
        )
        assert ok_cross_rg_mount.status_code == 201

        # Cross-namespace mount fails closed with 403 cross_namespace_forbidden.
        bad_mount = await client.post(
            f"/v3/threads/{t_a2.thread_id}/machines",
            json={"machine_id": m_other_ns.machine_id, "alias": "nope"},
        )
        assert bad_mount.status_code == 403
        assert bad_mount.json()["code"] == "cross_namespace_forbidden"

        evts = await client.get(f"/v3/threads/{t_a2.thread_id}/events")
        assert evts.status_code == 200
        assert [e["event_type"] for e in evts.json()["events"]] == [
            "turn_started",
            "input_ingested",
        ]

        evts_filtered = await client.get(
            f"/v3/threads/{t_a2.thread_id}/events",
            params={"event_types": "input_ingested"},
        )
        assert evts_filtered.status_code == 200
        assert [e["event_type"] for e in evts_filtered.json()["events"]] == ["input_ingested"]

        # Verify explicit DELETE unmount on a separate active mount on t_a2 so m_borrowed stays
        # exclusively mounted on t_a1 during archive_thread(retire_exclusive_machines=True)!
        tmp_mount = await client.post(
            f"/v3/threads/{t_a2.thread_id}/machines",
            json={"machine_id": m_borrowed.machine_id, "alias": "borrowed_tmp"},
        )
        assert tmp_mount.status_code == 201
        unmount = await client.delete(
            f"/v3/threads/{t_a2.thread_id}/machines/{m_borrowed.machine_id}"
        )
        assert unmount.status_code == 200
        assert unmount.json()["removed"] is True

        # Orthogonal archive: archiving ch_a1 detaches t_a1 without archiving t_a1 or retiring VM!
        arch_ch = await client.post(f"/v3/channels/{ch_a1.channel_id}/archive")
        assert arch_ch.status_code == 200
        assert arch_ch.json()["status"] == "archived"
        assert arch_ch.json()["detached_thread_ids"] == [t_a1.thread_id]
        assert (await client.get(f"/v3/threads/{t_a1.thread_id}")).json()["status"] == "idle"
        assert (await client.get(f"/v3/machines/{m_excl.machine_id}")).json()["status"] == "active"

        # Archiving t_a1 with retire_exclusive_machines=True retires ONLY same-RG exclusive m_excl
        # while detaching (and NEVER retiring) exclusively mounted cross-RG m_borrowed!
        arch_t1 = await client.post(
            f"/v3/threads/{t_a1.thread_id}/archive",
            json={"retire_exclusive_machines": True},
        )
        assert arch_t1.status_code == 200
        assert m_borrowed.machine_id in arch_t1.json()["detached_machine_ids"]
        assert arch_t1.json()["retired_machine_ids"] == [m_excl.machine_id]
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

        # Archiving t_a2 detaches ch_a2 without archiving ch_a2, and retires now-exclusive m_shared!
        arch_th = await client.post(
            f"/v3/threads/{t_a2.thread_id}/archive",
            json={"retire_exclusive_machines": True},
        )
        assert arch_th.status_code == 200
        assert arch_th.json()["detached_machine_ids"] == [m_shared.machine_id]
        assert arch_th.json()["retired_machine_ids"] == [m_shared.machine_id]
        ch_a2_after = (await client.get(f"/v3/channels/{ch_a2.channel_id}")).json()
        assert ch_a2_after["status"] == "active"
        assert all(m["actor_id"] != t_a2.thread_id for m in ch_a2_after["members"])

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
    gate = make_switchboard_stack(redis_client).egress_gate

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_th_ws")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        seed_th = await repositories.append_channel_message(
            session,
            channel_id=ch.channel_id,
            from_kind="user",
            from_id="u_1",
            body_text="seed th",
        )
        await enqueue_test_thread_input(
            session,
            thread_id=th.thread_id,
            channel_id=ch.channel_id,
            channel_message_id=seed_th.message.message_id,
        )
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
            assert (await _recv_json(ws))["type"] == "replay_event"
            assert (await _recv_json(ws))["type"] == "replay_end"
            assert registry.active_subscriptions == 2

            # Emit execution step -> thread subscription receives live_event seq=2.
            ep_th = f"thread:{th.thread_id}"
            async with pg_database.session() as session:
                ch_src = await session.get(SwitchboardSource, (ep_th, f"channel:{ch.channel_id}"))
                assert ch_src is not None
            await emit_execution_step_committed(
                database=pg_database,
                egress_gate=gate,
                endpoint_id=ep_th,
                thread_id=th.thread_id,
                fencing_token=token,
                turn_id="turn_t1",
                event_type="tool_result",
                payload={"ok": True},
                origin_source=ch_src,
            )
            live_ev = await _recv_json(ws)
            assert live_ev["sub_id"] == "s_th"
            assert live_ev["type"] == "live_event"
            assert live_ev["seq"] == 2

            # Stream a partial delta on ch so ch is recorded as streamed this turn,
            # then abort turn -> BOTH s_th and s_rg receive abort delta with exact reason!
            await gate.emit_text_delta(ep_th, ch_src, "turn_t1", "draft...")
            draft_frames = [await _recv_json(ws) for _ in range(2)]
            assert {f["sub_id"] for f in draft_frames} == {"s_th", "s_rg"}
            assert all(f["type"] == "ephemeral_delta" for f in draft_frames)

            await gate.abort_turn(ep_th, "turn_t1", "user_abort")
            abort_frames = [await _recv_json(ws) for _ in range(2)]
            assert {f["sub_id"] for f in abort_frames} == {"s_th", "s_rg"}
            for frame in abort_frames:
                assert frame["type"] == "ephemeral_delta"
                assert frame["delta"] == {"kind": "abort", "reason": "user_abort"}

            # Unsubscribe s_th, synchronize via ping->pong, verify registry decrements and
            # subsequent thread events are NOT forwarded to s_th!
            await ws.send(json.dumps({"type": "unsubscribe", "sub_id": "s_th"}))
            await ws.send(json.dumps({"type": "ping", "ts": 777}))
            assert await _recv_json(ws) == {"type": "pong", "ts": 777}
            assert registry.active_subscriptions == 1

            await emit_execution_step_committed(
                database=pg_database,
                egress_gate=gate,
                endpoint_id=ep_th,
                thread_id=th.thread_id,
                fencing_token=token,
                turn_id="turn_t2",
                event_type="tool_call",
                payload={"after": "unsubscribe"},
                origin_source=ch_src,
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


@pytest.mark.asyncio
async def test_gateway_v3_machine_unification_contracts_pg_redis(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """PG+Redis HTTP contracts: backends, source/fork, snapshots, attached, revocations."""
    from kaly.storage.redis import MACHINE_REVOCATIONS_CHANNEL

    revocation_payloads: list[dict[str, Any]] = []
    fail_delete_snapshot_ids: set[str] = set()

    def _on_revocation(payload: Mapping[str, Any]) -> None:
        revocation_payloads.append(dict(payload))

    artifact_store = LocalFsArtifactStore(
        data_dir=tmp_path / "artifacts",
        base_url="http://testserver",
        signing_secret="unif-secret",
    )
    dispatcher = RedisMachineCommandDispatcher(redis_client, default_timeout_seconds=5.0)
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        machine_dispatcher=dispatcher,
        artifact_store=artifact_store,
        api_token="unif-token",
        on_revocation=_on_revocation,
    )
    app = FastAPI()
    register_gateway(app, deps)
    headers = {"Authorization": "Bearer unif-token"}

    # Custom lightweight RPC loop that also lets us test delete_snapshot deleted=False (P1-16).
    stop = False

    async def _rpc_loop() -> None:
        seq = 0
        while not stop:
            item = await redis_client.raw.blpop(MACHINE_RPC_REQUEST_QUEUE, timeout=0.05)  # type: ignore[misc]
            if item is None:
                continue
            req = MachineRpcRequest.from_json(item[1])
            reply_key = machine_rpc_reply_key(req.request_id)
            if req.method == "create_machine":
                seq += 1
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "machine_ref": json.dumps(
                            {
                                "v": 1,
                                "backend": req.payload["backend_type"],
                                "ownership_mode": req.payload.get("ownership_mode", "managed"),
                                "sandbox_ref": {
                                    "backend": req.payload["backend_type"],
                                    "id": f"sbx_{seq}",
                                },
                            }
                        )
                    },
                )
            elif req.method == "fork_machine":
                seq += 1
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "machine_ref": json.dumps(
                            {
                                "v": 1,
                                "backend": req.payload["source_backend_type"],
                                "ownership_mode": "managed",
                                "sandbox_ref": {
                                    "backend": req.payload["source_backend_type"],
                                    "id": f"fork_{seq}",
                                },
                            }
                        ),
                        "actual_fidelity": "filesystem_only",
                    },
                )
            elif req.method == "create_snapshot":
                sid = req.payload.get("snapshot_id") or f"snap_unif_{seq}"
                ns = req.payload.get("namespace") or "ns_a"
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={
                        "snapshot_id": sid,
                        "snapshot_ref": f"artifact://{ns}/{sid}.tar.zst",
                        "actual_fidelity": "filesystem_only",
                    },
                )
            elif req.method == "delete_snapshot":
                sid = req.payload["snapshot_id"]
                ok_del = sid not in fail_delete_snapshot_ids
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"snapshot_id": sid, "deleted": ok_del, "supported": ok_del},
                )
            elif req.method in ("detach_machine", "retire_machine"):
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=True,
                    result={"ok": True},
                )
            else:
                resp = MachineRpcResponse(
                    request_id=req.request_id,
                    ok=False,
                    error=MachineRpcError(status_code=400, code="unknown", message=req.method),
                )
            await redis_client.raw.rpush(reply_key, resp.to_json())  # type: ignore[misc]
            await redis_client.raw.expire(reply_key, 30)

    await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)
    rpc_task = asyncio.create_task(_rpc_loop())

    # Subscribe to Redis MACHINE_REVOCATIONS_CHANNEL to verify real pub/sub delivery!
    pubsub = redis_client.raw.pubsub()
    await pubsub.subscribe(MACHINE_REVOCATIONS_CHANNEL)
    published_revocations: list[dict[str, Any]] = []

    async def _wait_revocation_matching(predicate: Callable[[dict[str, Any]], bool]) -> None:
        deadline = asyncio.get_running_loop().time() + 2.0
        while not any(predicate(p) for p in published_revocations) and (
            asyncio.get_running_loop().time() < deadline
        ):
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
            if msg and msg.get("type") == "message":
                published_revocations.append(json.loads(msg["data"]))

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
        ) as client:
            # 1. GET /v3/machine-backends fast-path OpenSOL discovery.
            r_backends = await client.get("/v3/machine-backends")
            assert r_backends.status_code == 200
            b_names = {b["backend"] for b in r_backends.json()["backends"]}
            assert {"local", "docker", "e2b", "ssh"}.issubset(b_names)

            # Create two RGs in ns_a and one RG in ns_b.
            rg_a1 = (await client.post("/v3/resource-groups", json={"namespace": "ns_a"})).json()[
                "resource_group_id"
            ]
            rg_a2 = (await client.post("/v3/resource-groups", json={"namespace": "ns_a"})).json()[
                "resource_group_id"
            ]
            rg_b = (await client.post("/v3/resource-groups", json={"namespace": "ns_b"})).json()[
                "resource_group_id"
            ]

            # 2. Managed exclusive_shell machine -> fork preserves access_mode!
            m_src = await client.post(
                f"/v3/resource-groups/{rg_a1}/machines",
                json={"backend_type": "docker", "access_mode": "exclusive_shell"},
            )
            assert m_src.status_code == 201
            src_id = m_src.json()["machine_id"]

            r_fork = await client.post(
                f"/v3/machines/{src_id}/fork",
                json={"fidelity": "filesystem_only", "target_resource_group_id": rg_a2},
            )
            assert r_fork.status_code == 201
            assert r_fork.json()["parent_machine_id"] == src_id
            assert r_fork.json()["resource_group_id"] == rg_a2
            assert r_fork.json()["access_mode"] == "exclusive_shell"

            # Same-ns source.kind="machine" works; cross-ns fails 403; attached+source fails 400!
            r_src_same = await client.post(
                f"/v3/resource-groups/{rg_a2}/machines",
                json={
                    "backend_type": "docker",
                    "source": {"kind": "machine", "machine_id": src_id},
                },
            )
            assert r_src_same.status_code == 201
            assert r_src_same.json()["parent_machine_id"] == src_id

            r_src_xns = await client.post(
                f"/v3/resource-groups/{rg_b}/machines",
                json={
                    "backend_type": "docker",
                    "source": {"kind": "machine", "machine_id": src_id},
                },
            )
            assert r_src_xns.status_code == 403

            r_att_fork = await client.post(
                f"/v3/resource-groups/{rg_a1}/machines",
                json={
                    "backend_type": "docker",
                    "ownership_mode": "attached",
                    "source": {"kind": "machine", "machine_id": src_id},
                },
            )
            assert r_att_fork.status_code == 400

            # 3. Snapshot survives source destroyed; cross-ns 403; 501 fail-closed; 404 post-delete.
            r_snap = await client.post(
                f"/v3/machines/{src_id}/snapshots", json={"label": "decoupled"}
            )
            assert r_snap.status_code == 201
            snap_id = r_snap.json()["snapshot_id"]

            # Destroy source machine in DB -> snapshot MUST still restore cleanly!
            async with pg_database.session() as s:
                row = await repositories.get_machine(s, src_id)
                assert row is not None
                row.status = "destroyed"
                await s.commit()

            r_from_snap = await client.post(
                f"/v3/resource-groups/{rg_a2}/machines",
                json={
                    "backend_type": "docker",
                    "source": {"kind": "snapshot", "snapshot_id": snap_id},
                },
            )
            assert r_from_snap.status_code == 201
            assert r_from_snap.json()["base_snapshot_id"] == snap_id

            r_snap_xns = await client.post(
                f"/v3/resource-groups/{rg_b}/machines",
                json={
                    "backend_type": "docker",
                    "source": {"kind": "snapshot", "snapshot_id": snap_id},
                },
            )
            assert r_snap_xns.status_code == 403

            # P1-16: Worker deleted=False fails closed (501) and retains PG row!
            fail_delete_snapshot_ids.add(snap_id)
            r_del_fail = await client.delete(f"/v3/snapshots/{snap_id}")
            assert r_del_fail.status_code == 501
            fail_delete_snapshot_ids.discard(snap_id)

            r_del_ok = await client.delete(f"/v3/snapshots/{snap_id}")
            assert r_del_ok.status_code == 200
            assert r_del_ok.json()["deleted"] is True

            # Restoring deleted snapshot returns 404!
            r_after_del = await client.post(
                f"/v3/resource-groups/{rg_a2}/machines",
                json={
                    "backend_type": "docker",
                    "source": {"kind": "snapshot", "snapshot_id": snap_id},
                },
            )
            assert r_after_del.status_code == 404

            # 4. Attached ownership 4-state lifecycle: active -> detached (never retired/destroyed).
            r_att = await client.post(
                f"/v3/resource-groups/{rg_a1}/machines",
                json={"backend_type": "ssh", "ownership_mode": "attached"},
            )
            assert r_att.status_code == 201
            att_id = r_att.json()["machine_id"]
            assert r_att.json()["ownership_mode"] == "attached"
            assert r_att.json()["status"] == "active"

            r_det = await client.post(f"/v3/machines/{att_id}/retire", json={})
            assert r_det.status_code == 200
            assert r_det.json()["status"] == "detached"
            assert (await client.get(f"/v3/machines/{att_id}")).json()["status"] == "detached"

            # 5. P0-1/P0-2: /v3/revocations & /v3/tombstones publish scoped revocations
            #    and invoke on_revocation!
            r_rev = await client.post(
                "/v3/revocations",
                json={"resource_group_ids": [rg_a1], "reason": "key_rotated"},
            )
            assert r_rev.status_code == 200
            await _wait_revocation_matching(
                lambda p: rg_a1 in (p.get("resource_group_ids") or [])
            )
            assert any(
                rg_a1 in (p.get("resource_group_ids") or []) for p in published_revocations
            )
            assert len(revocation_payloads) == 1
            assert rg_a1 in revocation_payloads[0]["resource_group_ids"]

            r_tomb = await client.post(
                "/v3/tombstones",
                json={"scope_type": "resource_group", "scope_id": rg_a2},
            )
            assert r_tomb.status_code == 200
            await _wait_revocation_matching(
                lambda p: p.get("scope_type") == "resource_group" and p.get("scope_id") == rg_a2
            )
            assert any(
                p.get("scope_type") == "resource_group" and p.get("scope_id") == rg_a2
                for p in published_revocations
            )
            assert len(revocation_payloads) == 2
            assert revocation_payloads[1]["preserve_gc_profiles"] is True
    finally:
        stop = True
        rpc_task.cancel()
        with suppress(asyncio.CancelledError):
            await rpc_task
        await pubsub.unsubscribe(MACHINE_REVOCATIONS_CHANNEL)
        await pubsub.aclose()
        await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)


@pytest.mark.asyncio
async def test_gateway_machine_rpc_worker_backends_fork_negatives_and_redis_revocations(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P2-5: Real MachineRpcWorker list_backends (custom + 401), fork negatives & Redis eviction."""
    from fastapi import FastAPI

    from kaly.gateway.machine_dispatch import RedisMachineCommandDispatcher
    from kaly.machine.backend import (
        DaemonDialConfig,
        MachineBackendProfile,
        MachineCapabilities,
        MachineCreateSpec,
        MachineHandle,
        MachineInspectResult,
    )
    from kaly.machine.keepalive import KeepAwakeManager
    from kaly.machine.opensol_runtime import OpenSolMachineRuntime
    from kaly.machine.registry import MachineBackendRegistry
    from kaly.machine.snapshots import PortableSnapshotBackend
    from kaly.spi.standalone import LocalFsArtifactStore
    from kaly.storage.redis import MACHINE_REVOCATIONS_CHANNEL
    from kaly.worker.machine_rpc import LocalMachineCommandDispatcher, MachineRpcWorker

    class _CustomGpuBackend:
        backend_type = "custom_gpu_pool"

        def capabilities(self, **_kw: Any) -> MachineCapabilities:
            return MachineCapabilities(
                ownership_mode="managed",
                sleep_behavior="ephemeral",
                supports_keep_awake=True,
                fork_fidelity="filesystem_only",
                snapshot_fidelity="filesystem_only",
            )

        async def create(self, spec: MachineCreateSpec) -> MachineHandle:
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type=self.backend_type,
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                ownership_mode=spec.ownership_mode,
                sandbox_id=f"gpu_{spec.machine_id}",
            )

        async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type=self.backend_type,
                state="running",
            )

        async def destroy(self, handle: MachineHandle) -> None:
            del handle

        async def keep_alive(self, handle: MachineHandle, *, ttl_seconds: int) -> None:
            del handle, ttl_seconds

    art_store = LocalFsArtifactStore(data_dir=tmp_path / "gw_rpc_art")
    snap_backend = PortableSnapshotBackend(art_store)
    local_root = tmp_path / "gw_rpc_local"
    local_prof = MachineBackendProfile(
        profile_id="boot_local_gw",
        backend="local",
        ownership_mode="managed",
        opensol_config={},
        local_root=str(local_root),
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"local": local_prof},
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        default_local_root=str(local_root),
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    registry.register(_CustomGpuBackend())  # type: ignore[arg-type]
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)
    local_disp = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        database=pg_database,
    )
    rpc_worker = MachineRpcWorker(
        redis=redis_client,
        dispatcher=local_disp,
        registry=registry,
        keep_awake_manager=keep_awake,
        enable_revocation_listener=True,
    )

    api_token = "tok_gw_rpc_secret"
    app = FastAPI()
    deps = GatewayDependencies(
        pg_database,
        redis_client,
        machine_dispatcher=RedisMachineCommandDispatcher(
            redis_client, default_timeout_seconds=10.0
        ),
        artifact_store=art_store,
        api_token=api_token,
    )
    register_gateway(app, deps)

    await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)
    rpc_worker.start()

    # Wait briefly for MachineRpcWorker revocation subscription to be active in Redis.
    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        subs = await redis_client.raw.pubsub_numsub(MACHINE_REVOCATIONS_CHANNEL)
        if subs and subs[0][1] >= 1:
            break
        await asyncio.sleep(0.02)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gw-rpc.test",
        ) as anon_client:
            # Unauthenticated GET /v3/machine-backends -> 401!
            assert (await anon_client.get("/v3/machine-backends")).status_code == 401

        headers = {"Authorization": f"Bearer {api_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gw-rpc.test",
            headers=headers,
        ) as client:
            # 1. GET /v3/machine-backends routed via REAL MachineRpcWorker includes custom backend!
            r_b = await client.get("/v3/machine-backends")
            assert r_b.status_code == 200
            backends_by_name = {b["backend"]: b for b in r_b.json()["backends"]}
            assert "custom_gpu_pool" in backends_by_name
            assert backends_by_name["custom_gpu_pool"]["custom"] is True
            assert "local" in backends_by_name

            rg_a = (await client.post("/v3/resource-groups", json={"namespace": "ns_gw_a"})).json()[
                "resource_group_id"
            ]
            rg_b = (await client.post("/v3/resource-groups", json={"namespace": "ns_gw_b"})).json()[
                "resource_group_id"
            ]

            # 2. Fork negative matrix: 404, 403 cross-ns, 400 attached, 409 retired, attached+snap!
            r_404 = await client.post("/v3/machines/mc_nonexistent/fork", json={})
            assert r_404.status_code == 404

            r_m = await client.post(
                f"/v3/resource-groups/{rg_a}/machines",
                json={"backend_type": "local", "ownership_mode": "managed"},
            )
            assert r_m.status_code == 201
            m_id = r_m.json()["machine_id"]

            # 403 cross-namespace fork
            assert (
                await client.post(
                    f"/v3/machines/{m_id}/fork",
                    json={"target_resource_group_id": rg_b},
                )
            ).status_code == 403

            # Capture snapshot, then reject attached + source.kind="snapshot" upfront with 400
            # BEFORE dispatching ANY RPC onto Redis!
            r_snap = await client.post(f"/v3/machines/{m_id}/snapshots", json={"label": "s"})
            assert r_snap.status_code == 201
            snap_id = r_snap.json()["snapshot_id"]
            rpc_create_calls = 0
            orig_local_create = local_disp.create_machine

            async def _spy_local_create(**kw: Any) -> dict[str, Any]:
                nonlocal rpc_create_calls
                rpc_create_calls += 1
                return await orig_local_create(**kw)

            local_disp.create_machine = _spy_local_create  # type: ignore[method-assign]
            try:
                r_att_snap = await client.post(
                    f"/v3/resource-groups/{rg_a}/machines",
                    json={
                        "backend_type": "local",
                        "ownership_mode": "attached",
                        "source": {"kind": "snapshot", "snapshot_id": snap_id},
                    },
                )
                assert r_att_snap.status_code == 400
                assert rpc_create_calls == 0
            finally:
                local_disp.create_machine = orig_local_create  # type: ignore[method-assign]

            # P2-1: POST /v3/machines/{id}/exec with keep_awake_seconds > 0 on non-keep-awake
            # local backend MUST NOT synthesize/persist a fake awake_until!
            r_local_exec = await client.post(
                f"/v3/machines/{m_id}/exec",
                json={"cmd": ["echo", "ok"], "keep_awake_seconds": 300},
            )
            assert r_local_exec.status_code == 200
            assert r_local_exec.json().get("keep_awake_supported") is False
            r_local_get = await client.get(f"/v3/machines/{m_id}")
            assert r_local_get.status_code == 200
            assert r_local_get.json()["awake_until"] is None

            # P2-10: cross-namespace create(source.kind="machine") -> 403 cross_namespace_forbidden;
            # same-namespace host fork into rg_a2 succeeds (201) with parent_machine_id linkage!
            r_cross_ns_create = await client.post(
                f"/v3/resource-groups/{rg_b}/machines",
                json={
                    "backend_type": "local",
                    "source": {"kind": "machine", "machine_id": m_id},
                },
            )
            assert r_cross_ns_create.status_code == 403
            assert r_cross_ns_create.json()["code"] == "cross_namespace_forbidden"

            rg_a2 = (
                await client.post("/v3/resource-groups", json={"namespace": "ns_gw_a"})
            ).json()["resource_group_id"]
            r_same_ns_rg = await client.post(
                f"/v3/machines/{m_id}/fork",
                json={"target_resource_group_id": rg_a2},
            )
            assert r_same_ns_rg.status_code == 201
            assert r_same_ns_rg.json()["resource_group_id"] == rg_a2
            assert r_same_ns_rg.json()["parent_machine_id"] == m_id
            assert (
                await client.post(
                    f"/v3/machines/{r_same_ns_rg.json()['machine_id']}/retire", json={}
                )
            ).status_code == 200

            # Attached machine fork -> 400 unsupported; detached source -> 409 invalid_state
            r_att = await client.post(
                f"/v3/resource-groups/{rg_a}/machines",
                json={"backend_type": "local", "ownership_mode": "attached"},
            )
            assert r_att.status_code == 201
            att_id = r_att.json()["machine_id"]
            assert (await client.post(f"/v3/machines/{att_id}/fork", json={})).status_code == 400
            assert (await client.post(f"/v3/machines/{att_id}/retire", json={})).status_code == 200
            assert (await client.get(f"/v3/machines/{att_id}")).json()["status"] == "detached"
            assert (await client.post(f"/v3/machines/{att_id}/fork", json={})).status_code == 409

            # Fork on retired AND destroyed machines -> 409 invalid_state
            r_m_ret = await client.post(
                f"/v3/resource-groups/{rg_a}/machines",
                json={"backend_type": "local", "ownership_mode": "managed"},
            )
            ret_id = r_m_ret.json()["machine_id"]
            assert (await client.post(f"/v3/machines/{ret_id}/retire", json={})).status_code == 200
            assert (await client.post(f"/v3/machines/{ret_id}/fork", json={})).status_code == 409
            async with pg_database.session() as s:
                await repositories.mark_machine_destroyed(s, ret_id)
                await s.commit()
            assert (await client.post(f"/v3/machines/{ret_id}/fork", json={})).status_code == 409

            # P2-10: Fork & create_machine(source.kind="machine") 409 machine_busy & 400 unsupported
            from kaly.gateway.errors import GatewayHTTPError as _GwErr

            orig_fork_fn = local_disp.fork_machine

            async def _busy_fork(**_kw: Any) -> dict[str, Any]:
                raise _GwErr(409, "machine_busy", "Active OAR session")

            local_disp.fork_machine = _busy_fork  # type: ignore[method-assign]
            try:
                r_f_busy = await client.post(f"/v3/machines/{m_id}/fork", json={})
                assert r_f_busy.status_code == 409
                assert r_f_busy.json()["code"] == "machine_busy"
                r_c_busy = await client.post(
                    f"/v3/resource-groups/{rg_a}/machines",
                    json={
                        "backend_type": "local",
                        "source": {"kind": "machine", "machine_id": m_id},
                    },
                )
                assert r_c_busy.status_code == 409
                assert r_c_busy.json()["code"] == "machine_busy"
            finally:
                local_disp.fork_machine = orig_fork_fn  # type: ignore[method-assign]

            # memory_and_fs on local -> 400 unsupported via create(source.kind="machine")
            r_c_unsup = await client.post(
                f"/v3/resource-groups/{rg_a}/machines",
                json={
                    "backend_type": "local",
                    "source": {
                        "kind": "machine",
                        "machine_id": m_id,
                        "fidelity": "memory_and_fs",
                    },
                },
            )
            assert r_c_unsup.status_code == 400

            # DB rollback on duplicate machine_id during fork & create(source=machine)
            # cleans up orphan workspace cleanly!
            conflict_id = "mc_fork_dup_conflict"
            async with pg_database.session() as s:
                await repositories.create_machine(
                    s,
                    resource_group_id=rg_a,
                    backend_type="local",
                    machine_ref="opensol://local/placeholder",
                    machine_id=conflict_id,
                )
                await s.commit()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://gw-rpc.test",
                headers=headers,
            ) as err_client:
                r_dup = await err_client.post(
                    f"/v3/machines/{m_id}/fork",
                    json={"machine_id": conflict_id},
                )
                assert r_dup.status_code in (409, 500)
                r_c_dup = await err_client.post(
                    f"/v3/resource-groups/{rg_a}/machines",
                    json={
                        "backend_type": "local",
                        "source": {"kind": "machine", "machine_id": m_id},
                        "machine_id": conflict_id,
                    },
                )
                assert r_c_dup.status_code in (409, 500)
            orphan_dir = local_root / "ns_gw_a" / rg_a / conflict_id
            assert not orphan_dir.exists()

            # 3. Real Redis keep_awake_cancel & scoped revocation eviction via MachineRpcWorker!
            r_gpu = await client.post(
                f"/v3/resource-groups/{rg_a}/machines",
                json={
                    "backend_type": "custom_gpu_pool",
                    "ownership_mode": "managed",
                    "keep_awake_seconds": 600,
                },
            )
            assert r_gpu.status_code == 201
            gpu_id = r_gpu.json()["machine_id"]
            assert keep_awake.get_state(gpu_id) is not None

            # Retiring the machine broadcasts keep_awake_cancel over Redis!
            ka_cancelled = asyncio.Event()
            orig_ka_cancel = keep_awake.cancel

            async def _spy_ka_cancel(mid: str, **kw: Any) -> bool:
                res = await orig_ka_cancel(mid, **kw)
                if mid == gpu_id:
                    ka_cancelled.set()
                return res

            keep_awake.cancel = _spy_ka_cancel  # type: ignore[method-assign]
            assert (await client.post(f"/v3/machines/{gpu_id}/retire", json={})).status_code == 200
            await asyncio.wait_for(ka_cancelled.wait(), timeout=3.0)
            assert keep_awake.get_state(gpu_id) is None

            # Scoped revocation on rg_a evicts rg_a's pooled backend entry while preserving rg_b!
            r_mb = await client.post(
                f"/v3/resource-groups/{rg_b}/machines",
                json={
                    "backend_type": "local",
                    "ownership_mode": "managed",
                    "options": {
                        "machine_profile": {
                            "profile_id": "prof_rg_b_iso",
                            "backend": "local",
                            "ownership_mode": "managed",
                            "opensol_config": {},
                            "local_root": str(local_root),
                            "daemon_dial": {"mode": "none"},
                        }
                    },
                },
            )
            assert r_mb.status_code == 201
            mb_id = r_mb.json()["machine_id"]
            assert runtime.pool_size >= 2

            pool_before = runtime.pool_size
            evicted_ev = asyncio.Event()
            orig_evict = registry.evict_credentials

            def _spy_evict(**kw: Any) -> int:
                n = orig_evict(**kw)
                evicted_ev.set()
                return n

            registry.evict_credentials = _spy_evict  # type: ignore[method-assign]
            r_rev = await client.post(
                "/v3/revocations",
                json={"resource_group_ids": [rg_a], "reason": "tenant_a_rotated"},
            )
            assert r_rev.status_code == 200
            await asyncio.wait_for(evicted_ev.wait(), timeout=3.0)
            assert runtime.pool_size < pool_before
            # Unrelated tenant rg_b's pool entry survived scoped eviction!
            assert runtime.pool_size >= 1

            # Clean up remaining machines & snapshot
            assert (await client.delete(f"/v3/snapshots/{snap_id}")).status_code == 200
            for cid in (m_id, mb_id):
                await client.post(f"/v3/machines/{cid}/retire", json={})
    finally:
        await rpc_worker.stop()
        await keep_awake.aclose()
        await registry.aclose()
        await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)


@pytest.mark.asyncio
async def test_production_worker_runtime_revocation_listener_cross_worker_keep_awake_and_archive(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P2-6: Real create_worker_runtime() + start()/stop(), pubsub_numsub == 2, live peer
    heartbeat cancellation over Redis, archive cancellation, and behavioral Stage-3 GC destroy().
    """
    from fastapi import FastAPI

    from kaly.app import create_worker_runtime
    from kaly.config import KalySettings
    from kaly.gateway.machine_dispatch import RedisMachineCommandDispatcher
    from kaly.machine.backend import (
        DaemonDialConfig,
        MachineBackendProfile,
        MachineCapabilities,
        MachineCreateSpec,
        MachineHandle,
        MachineInspectResult,
    )
    from kaly.machine.keepalive import KeepAwakeManager
    from kaly.machine.opensol_runtime import OpenSolMachineRuntime
    from kaly.machine.registry import MachineBackendRegistry
    from kaly.spi.standalone import StandaloneAdapterSettings, build_adapter
    from kaly.storage.redis import MACHINE_REVOCATIONS_CHANNEL
    from kaly.worker.machine_rpc import apply_machine_revocation_event
    from tests.test_machine_opensol_and_registry import _FakeOpenSolModule, _sample_descriptors

    class _PeerHibernateBackend:
        backend_type = "peer_hibernate"

        def capabilities(self, **_kw: Any) -> MachineCapabilities:
            return MachineCapabilities(
                ownership_mode="managed",
                sleep_behavior="hibernate_on_idle",
                supports_keep_awake=True,
                default_idle_sleep_seconds=300,
                opensol_raw={"sandbox_manager": {"sandbox": {"set_timeout": True}}},
            )

        async def create(self, spec: MachineCreateSpec) -> MachineHandle:
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type=self.backend_type,
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                ownership_mode=spec.ownership_mode,
                sandbox_id=f"ph_{spec.machine_id}",
            )

        async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
            return MachineInspectResult(
                machine_id=handle.machine_id, backend_type=self.backend_type, state="running"
            )

        async def destroy(self, handle: MachineHandle) -> None:
            del handle

        async def keep_alive(
            self, handle: MachineHandle, *, ttl_seconds: int | None = None
        ) -> None:
            del handle, ttl_seconds

    fake = _FakeOpenSolModule(_sample_descriptors())
    runtime_a = OpenSolMachineRuntime(
        profiles={
            "e2b": MachineBackendProfile(
                profile_id="boot_e2b_wr",
                backend="e2b",
                ownership_mode="managed",
                opensol_config={"api_key": "boot-wr-key"},
                daemon_dial=DaemonDialConfig(mode="none"),
            )
        },
        opensol_module=fake,
        default_local_root=str(tmp_path / "wr_local"),
    )
    registry_a = MachineBackendRegistry(opensol_runtime=runtime_a)
    peer_backend = _PeerHibernateBackend()
    registry_a.register(peer_backend)  # type: ignore[arg-type]

    # Assemble the REAL production WorkerRuntime (no __new__ shell!) with enable_machine_rpc=True.
    wr = create_worker_runtime(
        settings=KalySettings(
            worker_id="wk_prod_p26",
            worker_poll_interval_seconds=10.0,
            machine_local_root=str(tmp_path / "wr_local"),
            machine_oar_sessions_root=str(tmp_path / "wr_oar"),
        ),
        database=pg_database,
        redis=redis_client,
        integration=build_adapter(
            StandaloneAdapterSettings(artifact_data_dir=str(tmp_path / "wr_art"))
        ),
        registry=registry_a,
        enable_machine_rpc=True,
    )
    ka_worker_a = wr.keep_awake_manager

    # Second peer worker's KeepAwakeManager subscribing to MACHINE_REVOCATIONS_CHANNEL!
    ka_worker_b = KeepAwakeManager(max_keep_awake_seconds=3600, heartbeat_interval_seconds=0.5)
    peer_registry = MachineBackendRegistry()
    peer_stop = asyncio.Event()

    async def _peer_listener() -> None:
        async for _, payload in redis_client.subscribe_json(MACHINE_REVOCATIONS_CHANNEL):
            await apply_machine_revocation_event(
                registry=peer_registry,
                keep_awake_manager=ka_worker_b,
                payload=payload,
            )
            if peer_stop.is_set():
                return

    await wr.start()
    peer_listener_task = asyncio.create_task(_peer_listener())

    # Wait for BOTH real WorkerRuntime and peer listener subscriptions to be active, and assert
    # pubsub_numsub == 2 (proving WorkerRuntime owns the single sub, not duplicated by RpcWorker!).
    deadline = asyncio.get_running_loop().time() + 3.0
    sub_count = 0
    while asyncio.get_running_loop().time() < deadline:
        subs = await redis_client.raw.pubsub_numsub(MACHINE_REVOCATIONS_CHANNEL)
        sub_count = int(subs[0][1]) if subs else 0
        if sub_count >= 2:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    subs_stable = await redis_client.raw.pubsub_numsub(MACHINE_REVOCATIONS_CHANNEL)
    assert int(subs_stable[0][1]) == 2

    app = FastAPI()
    register_gateway(
        app,
        GatewayDependencies(
            pg_database,
            redis_client,
            machine_dispatcher=RedisMachineCommandDispatcher(
                redis_client, default_timeout_seconds=10.0
            ),
        ),
    )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://wr-gw.test",
        ) as client:
            rg = (await client.post("/v3/resource-groups", json={"namespace": "ns_wr"})).json()[
                "resource_group_id"
            ]
            r_pe = await client.post(
                f"/v3/resource-groups/{rg}/machines",
                json={"backend_type": "peer_hibernate", "ownership_mode": "managed"},
            )
            assert r_pe.status_code == 201
            pe_id = r_pe.json()["machine_id"]
            pe_handle = MachineHandle(
                machine_id=pe_id,
                backend_type="peer_hibernate",
                namespace="ns_wr",
                resource_group_id=rg,
                ownership_mode="managed",
            )

            async def _wait_for(pred: Any, *, max_steps: int = 150) -> None:
                for _ in range(max_steps):
                    if pred():
                        return
                    await asyncio.sleep(0.02)

            # 1. Cross-worker positive keep_awake replace_before cancels OLDER live heartbeat task!
            st_b1 = await ka_worker_b.keep_awake(
                peer_backend,  # type: ignore[arg-type]
                pe_handle,
                requested_ttl_seconds=600,
                enable_heartbeat=True,
            )
            assert st_b1.heartbeat_active is True
            assert ka_worker_b.get_state(pe_id) is not None
            await asyncio.sleep(0.05)
            r_ka_pos = await client.post(
                f"/v3/machines/{pe_id}/keep-awake", json={"duration_seconds": 300}
            )
            assert r_ka_pos.status_code == 200
            await _wait_for(lambda: ka_worker_b.get_state(pe_id) is None)
            assert ka_worker_b.get_state(pe_id) is None
            assert ka_worker_a.get_state(pe_id) is not None

            # 2. Cross-worker keep_awake(0) cancels BOTH worker A and peer worker B's live task!
            st_b2 = await ka_worker_b.keep_awake(
                peer_backend,  # type: ignore[arg-type]
                pe_handle,
                requested_ttl_seconds=600,
                enable_heartbeat=True,
            )
            assert st_b2.heartbeat_active is True
            r_ka_zero = await client.post(
                f"/v3/machines/{pe_id}/keep-awake", json={"duration_seconds": 0}
            )
            assert r_ka_zero.status_code == 200
            await _wait_for(lambda: ka_worker_b.get_state(pe_id) is None)
            assert ka_worker_b.get_state(pe_id) is None
            assert ka_worker_a.get_state(pe_id) is None

            # 3. archive_thread with retire_exclusive_machines=True publishes keep_awake_cancel
            #    over Redis cancelling peer Worker B's live heartbeats; archive_channel detaches
            #    Threads orthogonally WITHOUT retiring exclusive Machines!
            ch_r = await client.post("/v3/channels", json={"resource_group_id": rg})
            assert ch_r.status_code == 201
            ch_id = ch_r.json()["channel_id"]
            th1_r = await client.post(
                "/v3/threads",
                json={
                    "resource_group_id": rg,
                    "channel_memberships": [{"channel_id": ch_id, "role": "member"}],
                },
            )
            assert th1_r.status_code == 201
            th1_id = th1_r.json()["thread_id"]
            th2_r = await client.post(
                "/v3/threads",
                json={
                    "resource_group_id": rg,
                    "channel_memberships": [{"channel_id": ch_id, "role": "member"}],
                },
            )
            assert th2_r.status_code == 201
            th2_id = th2_r.json()["thread_id"]
            m_th1 = (
                await client.post(
                    f"/v3/resource-groups/{rg}/machines",
                    json={"backend_type": "peer_hibernate", "ownership_mode": "managed"},
                )
            ).json()["machine_id"]
            m_th2 = (
                await client.post(
                    f"/v3/resource-groups/{rg}/machines",
                    json={"backend_type": "peer_hibernate", "ownership_mode": "managed"},
                )
            ).json()["machine_id"]
            assert (
                await client.post(
                    f"/v3/threads/{th1_id}/machines",
                    json={"machine_id": m_th1, "alias": "exc1"},
                )
            ).status_code == 201
            assert (
                await client.post(
                    f"/v3/threads/{th2_id}/machines",
                    json={"machine_id": m_th2, "alias": "exc2"},
                )
            ).status_code == 201
            for ex_mid in (m_th1, m_th2):
                st_ex = await ka_worker_b.keep_awake(
                    peer_backend,  # type: ignore[arg-type]
                    MachineHandle(
                        machine_id=ex_mid,
                        backend_type="peer_hibernate",
                        namespace="ns_wr",
                        resource_group_id=rg,
                        ownership_mode="managed",
                    ),
                    requested_ttl_seconds=600,
                    enable_heartbeat=True,
                )
                assert st_ex.heartbeat_active is True
            r_arch_th = await client.post(
                f"/v3/threads/{th1_id}/archive",
                json={"retire_exclusive_machines": True},
            )
            assert r_arch_th.status_code == 200
            await _wait_for(lambda: ka_worker_b.get_state(m_th1) is None)
            assert ka_worker_b.get_state(m_th1) is None

            r_arch_ch = await client.post(f"/v3/channels/{ch_id}/archive")
            assert r_arch_ch.status_code == 200
            assert r_arch_ch.json()["detached_thread_ids"] == [th2_id]
            # Channel archive is orthogonal: m_th2 stays active & keeps heartbeat until th2 goes.
            r_m_th2 = await client.get(f"/v3/machines/{m_th2}")
            assert r_m_th2.status_code == 200
            assert r_m_th2.json()["status"] == "active"
            assert ka_worker_b.get_state(m_th2) is not None

            r_arch_th2 = await client.post(
                f"/v3/threads/{th2_id}/archive",
                json={"retire_exclusive_machines": True},
            )
            assert r_arch_th2.status_code == 200
            await _wait_for(lambda: ka_worker_b.get_state(m_th2) is None)
            assert ka_worker_b.get_state(m_th2) is None

            # 4. Stage-3 Tombstone via real WorkerRuntime._run_revocation_listener evicts pool
            #    while preserving GC credentials behaviorally (Stage-3 destroy() succeeds with
            #    original tenant api_key and leaves pool_size == 0; zero private-dict access!).
            r_tomb_m = await client.post(
                f"/v3/resource-groups/{rg}/machines",
                json={
                    "backend_type": "e2b",
                    "ownership_mode": "managed",
                    "options": {
                        "machine_profile": {
                            "profile_id": "prof_wr_tomb",
                            "backend": "e2b",
                            "ownership_mode": "managed",
                            "opensol_config": {"api_key": "tomb-wr-secret"},
                            "daemon_dial": {"mode": "none"},
                        }
                    },
                },
            )
            assert r_tomb_m.status_code == 201
            tomb_mid = r_tomb_m.json()["machine_id"]
            assert runtime_a.pool_size == 1

            async with pg_database.session() as s:
                tomb_row = await repositories.get_machine(s, tomb_mid)
                assert tomb_row is not None
                tomb_handle = MachineHandle.from_machine_ref(
                    tomb_row.machine_ref,
                    machine_id=tomb_row.machine_id,
                    backend_type=tomb_row.backend_type,
                    namespace=tomb_row.namespace,
                    resource_group_id=tomb_row.resource_group_id,
                    ownership_mode=tomb_row.ownership_mode,
                )

            r_tomb = await client.post(
                "/v3/tombstones",
                json={"scope_type": "resource_group", "scope_id": rg, "reason": "gdpr"},
            )
            assert r_tomb.status_code == 200
            await _wait_for(lambda: runtime_a.pool_size == 0)
            assert runtime_a.pool_size == 0

            # Behavioral Stage-3 GC proof: destroy() re-opens backend with preserved tenant key
            # and cleans up its orphaned pool entry back to 0!
            creations_before_gc = len(fake.backend_creations)
            await runtime_a.destroy(tomb_handle)
            assert len(fake.backend_creations) == creations_before_gc + 1
            assert fake.backend_creations[-1] == ("e2b", {"api_key": "tomb-wr-secret"})
            assert runtime_a.pool_size == 0
    finally:
        peer_stop.set()
        peer_listener_task.cancel()
        with suppress(asyncio.CancelledError):
            await peer_listener_task
        await wr.stop()
        await ka_worker_b.aclose()
        await peer_registry.aclose()
        await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)
        await redis_client.raw.delete(MACHINE_RPC_REQUEST_QUEUE)
