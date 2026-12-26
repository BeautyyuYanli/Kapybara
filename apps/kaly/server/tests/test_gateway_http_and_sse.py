"""Contract tests for Kaly HTTP API v3 (direct Tier-1 Machine ops) & Standard SSE stream."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI

from kaly.gateway import GatewayDependencies, register_gateway
from kaly.machine.backend import (
    ExecCapabilitiesProjection,
    ExecResult,
    FilesCapabilitiesProjection,
    ForkResult,
    LogicalSnapshotResult,
    MachineBackendProfile,
    MachineCapabilities,
    MachineCreateSpec,
    MachineHandle,
    MachineInspectResult,
    MachineOwnershipMode,
    RequestedForkFidelity,
)
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.service import MachineService
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.redis import thread_events_key


class _FakeTier1Backend:
    """In-memory fake Tier-1 OpenSOL MachineBackend for direct Gateway tests (zero Redis RPC)."""

    backend_type = "fake_sandbox"

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.destroyed: list[str] = []

    def capabilities(
        self,
        *,
        profile: MachineBackendProfile | None = None,
        ownership_mode: MachineOwnershipMode | None = None,
    ) -> MachineCapabilities:
        del profile
        mode = ownership_mode or "managed"
        return MachineCapabilities(
            ownership_mode=mode,
            sleep_behavior="hibernate_on_idle" if mode == "managed" else "never",
            supports_keep_awake=mode == "managed",
            fork_fidelity="memory_and_fs" if mode == "managed" else "none",
            snapshot_fidelity="memory_and_fs" if mode == "managed" else "none",
            exec=ExecCapabilitiesProjection(supports_stdin=True, supports_timeout=True),
            files=FilesCapabilitiesProjection(
                enabled=True, mode="rw", supports_list=False, via="opensol_transfer"
            ),
        )

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type=self.backend_type,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            ownership_mode=spec.ownership_mode,
            sandbox_id=f"sb_{spec.machine_id}",
            capabilities=self.capabilities(ownership_mode=spec.ownership_mode),
        )

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        return MachineInspectResult(
            machine_id=handle.machine_id, backend_type=self.backend_type, state="running"
        )

    async def exec(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes = b"",
        timeout_seconds: float | None = None,
        shell: bool = False,
        max_output_bytes: int = 1_048_576,
    ) -> ExecResult:
        del handle, cwd, env, stdin, timeout_seconds, shell, max_output_bytes
        text = command if isinstance(command, str) else " ".join(command)
        return ExecResult(exit_code=0, stdout=f"ran:{text}".encode(), stderr=b"")

    async def keep_alive(
        self, handle: MachineHandle, *, ttl_seconds: int | None = None
    ) -> None:
        del handle, ttl_seconds

    async def fork_machine(
        self,
        source_handle: MachineHandle,
        *,
        target_machine_id: str,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: RequestedForkFidelity = "auto",
    ) -> ForkResult:
        actual = "filesystem_only" if fidelity == "filesystem_only" else "memory_and_fs"
        caps = self.capabilities(ownership_mode="managed")
        return ForkResult(
            handle=MachineHandle(
                machine_id=target_machine_id,
                backend_type=self.backend_type,
                namespace=target_namespace,
                resource_group_id=target_resource_group_id,
                ownership_mode="managed",
                sandbox_id=f"sb_{target_machine_id}",
                capabilities=caps,
            ),
            actual_fidelity=actual,  # type: ignore[arg-type]
            capabilities=caps,
        )

    async def create_snapshot(
        self,
        source_handle: MachineHandle,
        *,
        fidelity: RequestedForkFidelity = "auto",
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LogicalSnapshotResult:
        del label, metadata
        actual = "filesystem_only" if fidelity == "filesystem_only" else "memory_and_fs"
        return LogicalSnapshotResult(
            snapshot_ref=f"snapref://{source_handle.machine_id}",
            actual_fidelity=actual,  # type: ignore[arg-type]
        )

    async def transfer_write_file(
        self, handle: MachineHandle, path: str, data: bytes
    ) -> dict[str, Any]:
        self.files[f"{handle.machine_id}:{path}"] = data
        return {"path": path, "size_bytes": len(data)}

    async def transfer_read_file(
        self,
        handle: MachineHandle,
        path: str,
        *,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        del offset, limit
        raw = self.files.get(f"{handle.machine_id}:{path}", b"")
        return {"path": path, "content": raw.decode("utf-8")}

    async def transfer_download_file(self, handle: MachineHandle, path: str) -> dict[str, Any]:
        raw = self.files.get(f"{handle.machine_id}:{path}", b"")
        return {"path": path, "content": raw, "content_type": "application/octet-stream"}

    async def destroy(self, handle: MachineHandle) -> None:
        self.destroyed.append(handle.machine_id)


def _build_test_gateway(
    sqlite_db: Database,
    fake_redis: Any,
    tmp_path: Any,
    *,
    api_token: str | None = "secret-token",
) -> tuple[FastAPI, _FakeTier1Backend, KeepAwakeManager]:
    registry = MachineBackendRegistry()
    backend = _FakeTier1Backend()
    registry.register(backend)
    ka = KeepAwakeManager()
    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    machine_svc = MachineService(
        registry=registry, keep_awake_manager=ka, artifact_store=store
    )
    app = FastAPI()
    deps = GatewayDependencies(
        sqlite_db,
        fake_redis,
        machine_service=machine_svc,
        artifact_store=store,
        api_token=api_token,
        sse_keepalive_seconds=1.0,
    )
    register_gateway(app, deps)
    return app, backend, ka


@pytest.mark.asyncio
async def test_gateway_http_control_plane_and_direct_machine_ops(
    sqlite_db: Database,
    fake_redis: Any,
    tmp_path: Any,
) -> None:
    app, backend, ka = _build_test_gateway(sqlite_db, fake_redis, tmp_path)
    headers = {"Authorization": "Bearer secret-token"}

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://kaly.test"
    ) as client:
        # Public probes work without auth; protected routes fail closed with 401.
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 200
        assert (await client.get("/v3/backends")).status_code == 401
        assert (await client.get("/v3/backends", headers=headers)).status_code == 200

        # 1. Create ResourceGroup
        rg = (
            await client.post("/v3/resource-groups", json={"namespace": "team1"}, headers=headers)
        ).json()
        rg_id = rg["resource_group_id"]

        # 2. Direct Tier-1 Machine create -> exec -> keep-awake -> files -> fork -> snapshot
        m_resp = await client.post(
            f"/v3/resource-groups/{rg_id}/machines",
            json={"backend_type": "fake_sandbox", "keep_awake_seconds": 120},
            headers=headers,
        )
        assert m_resp.status_code == 201
        mid = m_resp.json()["machine_id"]

        exec_resp = await client.post(
            f"/v3/machines/{mid}/exec", json={"cmd": "echo hi"}, headers=headers
        )
        assert exec_resp.status_code == 200
        assert exec_resp.json()["stdout"] == "ran:echo hi"

        w_resp = await client.post(
            f"/v3/machines/{mid}/files/write",
            json={"path": "notes.txt", "content": "hello world"},
            headers=headers,
        )
        assert w_resp.status_code == 200
        r_resp = await client.post(
            f"/v3/machines/{mid}/files/read", json={"path": "notes.txt"}, headers=headers
        )
        assert r_resp.json()["content"] == "hello world"

        up_resp = await client.post(
            f"/v3/machines/{mid}/files/upload?path=bin.dat",
            content=b"\x01\x02\x03",
            headers=headers,
        )
        assert up_resp.status_code == 200
        dl_resp = await client.post(
            f"/v3/machines/{mid}/files/download", json={"path": "bin.dat"}, headers=headers
        )
        assert dl_resp.content == b"\x01\x02\x03"

        # Fork & Snapshot
        fork_resp = await client.post(
            f"/v3/machines/{mid}/fork", json={"fidelity": "memory_and_fs"}, headers=headers
        )
        assert fork_resp.status_code == 201
        assert fork_resp.json()["actual_fidelity"] == "memory_and_fs"

        snap_resp = await client.post(
            f"/v3/machines/{mid}/snapshots", json={"label": "v1"}, headers=headers
        )
        assert snap_resp.status_code == 201
        snap_id = snap_resp.json()["snapshot_id"]
        assert (await client.delete(f"/v3/snapshots/{snap_id}", headers=headers)).status_code == 200

        # 3. Unified Thread + Switchboard sources/inbox/poll/withdraw/reset-context/archive
        th = (
            await client.post(
                "/v3/threads",
                json={
                    "resource_group_id": rg_id,
                    "sources": [{"source_id": "room:r1", "display_name": "General"}],
                    "machine_mounts": [{"machine_id": mid, "alias": "dev", "is_default": True}],
                },
                headers=headers,
            )
        ).json()
        tid = th["thread_id"]
        assert len(th["sources"]) == 1
        assert len(th["machines"]) == 1

        inb = await client.post(
            f"/v3/threads/{tid}/inbox",
            json={"source_id": "room:r1", "priority": "low", "content": "bg task"},
            headers=headers,
        )
        assert inb.status_code == 201
        assert inb.json()["inbox_seq"] == 1

        poll = await client.post(f"/v3/threads/{tid}/poll", headers=headers)
        assert poll.json()["woken"] is True

        reset = await client.post(f"/v3/threads/{tid}/reset-context", headers=headers)
        assert reset.status_code == 200
        assert reset.json()["kind"] == "reset_context"

        # Retire ResourceGroup cascades cleanly and invokes direct destroy
        ret = await client.post(f"/v3/resource-groups/{rg_id}/retire", headers=headers)
        assert ret.status_code == 200
        assert mid in backend.destroyed
    await ka.aclose()


@pytest.mark.asyncio
async def test_sse_stream_replay_live_dedup_deltas_and_revocation(
    sqlite_db: Database,
    fake_redis: Any,
    tmp_path: Any,
) -> None:
    app, _backend, ka = _build_test_gateway(sqlite_db, fake_redis, tmp_path)
    headers = {"Authorization": "Bearer secret-token"}

    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session)
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        th.has_pending_work = True
        await session.flush()
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1")
        token = claimed[0].fencing_token
        ev1, _ = await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="input_ingested",
            payload_json={"rendered_text": "hello"},
        )
        await session.commit()

    # Schedule live Redis frames after stream connects: duplicate seq 1, delta, live seq 2, revoke.
    async def _publisher() -> None:
        await asyncio.sleep(0.05)
        topic = thread_events_key(th.thread_id)
        await fake_redis.publish_json(
            topic,
            {
                "type": "live_event",
                "thread_id": th.thread_id,
                "seq": ev1.seq,  # duplicate -> MUST be deduped!
                "event": {"event_id": ev1.event_id, "seq": ev1.seq, "event_type": "input_ingested"},
            },
        )
        await fake_redis.publish_json(
            topic,
            {
                "type": "delta",
                "thread_id": th.thread_id,
                "turn_id": "trn_1",
                "step": 1,
                "kind": "text",
                "text": "streaming...",
            },
        )
        await fake_redis.publish_json(
            topic,
            {
                "type": "live_event",
                "thread_id": th.thread_id,
                "seq": 2,
                "event": {
                    "event_id": "evt_2",
                    "thread_id": th.thread_id,
                    "seq": 2,
                    "event_type": "reply_committed",
                    "payload": {"source_id": "room:r1", "text": "streaming..."},
                },
            },
        )
        await fake_redis.publish_json(
            topic,
            {
                "type": "stream_control",
                "action": "revoked",
                "reason": "test_done",
            },
        )

    pub_task = asyncio.create_task(_publisher())
    frames: list[dict[str, Any]] = []
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://kaly.test"
    ) as client:
        async with client.stream(
            "GET",
            f"/v3/threads/{th.thread_id}/stream?after_seq=0&include_deltas=true",
            headers=headers,
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            cur_id: str | None = None
            cur_event: str | None = None
            async for line in resp.aiter_lines():
                if line.startswith("id: "):
                    cur_id = line.removeprefix("id: ")
                elif line.startswith("event: "):
                    cur_event = line.removeprefix("event: ")
                elif line.startswith("data: "):
                    frames.append(
                        {
                            "id": cur_id,
                            "event": cur_event,
                            "data": json.loads(line.removeprefix("data: ")),
                        }
                    )
                    cur_id = None
                    cur_event = None
    await pub_task
    await ka.aclose()

    event_names = [f["event"] for f in frames]
    assert event_names == ["replay_event", "replay_end", "delta", "live_event", "error"]
    assert frames[0]["id"] == "1"
    assert frames[1]["data"]["last_seq"] == 1
    assert frames[2]["id"] is None  # delta NEVER carries id:
    assert frames[2]["data"]["kind"] == "text"
    assert frames[3]["id"] == "2"
    assert frames[4]["data"]["code"] == "revoked"
