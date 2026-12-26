"""Full-stack E2E tests for Split-Mode Machine RPC and all three ``KALY_MODE`` topologies.

Covers Required Test Coverage #7 and #8:
- Unit coverage of ``_map_domain_error``, ``MachineRpcWorker`` error/limit paths
  (``400``/``413``/``404``/``410``/``503``), ``LocalMachineCommandDispatcher``
  ``MachineDaemonClient`` delegation + keep-awake lease key tracking across
  ``machine_id`` mismatch, and standalone ``create_worker_runtime`` infra cleanup.
- Split-mode Gateway (``KALY_MODE=gateway`` + ``RedisMachineCommandDispatcher``) <->
  Redis RPC <-> Worker (``MachineRpcWorker`` + ``LocalMachineCommandDispatcher``) E2E:
  ``create_machine`` -> ``exec`` -> ``files/write`` + ``files/read`` + ``files/list`` +
  ``upload``/``download`` -> ``keep-awake`` -> ``snapshots`` (create + restore into
  second Machine + delete) -> ``retire`` -> Worker GC ``destroyed``.
- Full ``KALY_MODE=worker`` (rejects ``create_app``, zero inbound listening TCP
  ports, never imports ``uvicorn``, writes atomic ``worker_health_file`` heartbeat, AND
  executes real Machine RPC + Thread turn), ``KALY_MODE=gateway``, and
  ``KALY_MODE=all`` (HTTP deliver -> in-process ``WorkerPool`` turn + direct
  Machine ``create``/``exec`` -> graceful shutdown) smoke tests.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from kaly.app import create_app, create_worker_runtime, run_worker
from kaly.config import KalySettings
from kaly.gateway.errors import GatewayHTTPError
from kaly.gateway.machine_dispatch import (
    MachineRpcRequest,
    RedisMachineCommandDispatcher,
)
from kaly.machine.backend import (
    ControlEndpoint,
    DaemonDialConfig,
    DaemonDialMode,
    ExecResult,
    FilesCapabilitiesProjection,
    MachineBackendProfile,
    MachineCapabilities,
    MachineConfigError,
    MachineCreateSpec,
    MachineDaemonError,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
    MachineUnavailableError,
    SnapshotError,
)
from kaly.machine.daemon_client import FileEntry, FileWriteResult
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.opensol_runtime import OpenSolMachineRuntime
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.snapshots import PortableSnapshotBackend
from kaly.spi.plumbing import KalyMetrics
from kaly.spi.protocols import (
    AdmissionRequest,
    AdmissionResult,
    IntegrationAdapter,
    ModelStreamChunk,
)
from kaly.spi.standalone import LocalFsArtifactStore, OtelTelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.redis import RedisClient
from kaly.worker.machine_rpc import (
    LocalMachineCommandDispatcher,
    MachineRpcWorker,
    _map_domain_error,
)
from kaly.worker.maintenance import LeaderMaintenanceRunner

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _listening_tcp_socket_inodes_for_pid(pid: int) -> set[str]:
    """Return listening TCP socket inodes owned by ``pid`` using Linux ``/proc``."""
    fd_dir = Path(f"/proc/{pid}/fd")
    if not fd_dir.is_dir():
        return set()
    owned_inodes: set[str] = set()
    for entry in fd_dir.iterdir():
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            owned_inodes.add(target[len("socket:[") : -1])

    listening: set[str] = set()
    for proc_net in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not proc_net.is_file():
            continue
        lines = proc_net.read_text(encoding="ascii", errors="ignore").splitlines()[1:]
        for line in lines:
            parts = line.split()
            if len(parts) < 10:
                continue
            state = parts[3]  # "0A" == TCP_LISTEN
            inode = parts[9]
            if state == "0A" and inode in owned_inodes:
                listening.add(inode)
    return listening


class _E2EAdmission:
    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        _ = request
        return AdmissionResult(
            config_hash="cfg_e2e_v1",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-e2e"},
        )


class _E2EModelGateway:
    def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        async def _gen() -> AsyncIterator[ModelStreamChunk]:
            yield ModelStreamChunk(kind="text_delta", text="E2E ")
            yield ModelStreamChunk(kind="text_delta", text="ALL-MODE REPLY!")
            yield ModelStreamChunk(
                kind="usage",
                usage={"input_tokens": 9, "output_tokens": 6, "total_tokens": 15},
            )
            yield ModelStreamChunk(kind="done", finish_reason="stop")

        return _gen()

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        return {
            "content": "E2E ALL-MODE REPLY!",
            "tool_calls": [],
            "usage": {"input_tokens": 9, "output_tokens": 6, "total_tokens": 15},
            "finish_reason": "stop",
        }


class _NoopCallbacks:
    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        return None


def _make_e2e_integration(tmp_path: Path) -> tuple[IntegrationAdapter, KalyMetrics]:
    metrics = KalyMetrics()
    telemetry = OtelTelemetrySink(metrics=metrics)
    adapter = IntegrationAdapter(
        name="test-e2e",
        admission=_E2EAdmission(),
        model_gateway=_E2EModelGateway(),
        artifact_store=LocalFsArtifactStore(data_dir=tmp_path / "artifacts"),
        actor_callbacks=_NoopCallbacks(),
        telemetry=telemetry,
    )
    return adapter, metrics


# ---------------------------------------------------------------------------
# Unit Tests (No External Services Required)
# ---------------------------------------------------------------------------


def test_create_app_rejects_worker_mode_and_does_not_import_uvicorn() -> None:
    with pytest.raises(ValueError, match="KALY_MODE='worker'"):
        create_app(KalySettings(mode="worker"))

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, kaly.app; assert 'uvicorn' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"uvicorn leaked into kaly.app import: {proc.stderr}"


def test_map_domain_error_all_http_statuses() -> None:
    from kaly.machine import MachineBusyError, MachineUnsupportedError

    assert _map_domain_error(MachineLostError("gone")).status_code == 410
    assert _map_domain_error(MachineUnavailableError("down")).status_code == 503
    assert _map_domain_error(MachineConfigError("bad cfg")).status_code == 400
    assert _map_domain_error(MachineBusyError("busy")).status_code == 409
    assert _map_domain_error(MachineUnsupportedError("unsupported")).status_code == 400
    assert _map_domain_error(SnapshotError("missing", code="snapshot_not_found")).status_code == 404
    assert _map_domain_error(SnapshotError("corrupt", code="snapshot_io")).status_code == 500
    assert _map_domain_error(MachineDaemonError("bad gw", status_code=502)).status_code == 502
    assert _map_domain_error(FileNotFoundError("no file")).status_code == 404
    assert _map_domain_error(PermissionError("denied")).status_code == 403
    assert _map_domain_error(ValueError("bad val")).status_code == 400
    assert _map_domain_error(RuntimeError("unexpected")).status_code == 500
    passthrough = GatewayHTTPError(418, "teapot", "short")
    assert _map_domain_error(passthrough) is passthrough


@pytest.mark.asyncio
async def test_machine_rpc_worker_error_and_limit_paths(tmp_path: Path) -> None:
    class _FaultBackend:
        backend_type = "fault"

        def capabilities(
            self,
            *,
            profile: MachineBackendProfile | None = None,
            ownership_mode: Any = None,
        ) -> MachineCapabilities:
            del profile, ownership_mode
            return MachineCapabilities(
                ownership_mode="managed",
                sleep_behavior="ephemeral",
                supports_keep_awake=True,
            )

        async def create(self, spec: MachineCreateSpec) -> MachineHandle:
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type="fault",
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                sandbox_id="sb-1",
            )

        async def exec(self, handle: MachineHandle, command: Any, **_kw: Any) -> ExecResult:
            if command == "lost":
                raise MachineLostError("container vanished")
            raise MachineUnavailableError("daemon offline")

        async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
            return MachineInspectResult(
                machine_id=handle.machine_id, backend_type="fault", state="running"
            )

        async def get_control_endpoint(
            self, handle: MachineHandle, *, dial_mode: DaemonDialMode | None = None
        ) -> ControlEndpoint:
            raise MachineUnavailableError("no endpoint")

        async def keep_alive(
            self, handle: MachineHandle, *, ttl_seconds: int | None = None
        ) -> None:
            return None

        async def stop_idle(self, handle: MachineHandle) -> bool:
            return True

        async def destroy(self, handle: MachineHandle) -> None:
            return None

    profile = MachineBackendProfile(
        profile_id="local-lim",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    registry.register(_FaultBackend())
    ka = KeepAwakeManager()
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry, keep_awake_manager=ka, max_binary_bytes=8
    )
    # MachineRpcWorker.handle_request does not touch Redis directly.
    worker = MachineRpcWorker(redis=None, dispatcher=dispatcher)  # type: ignore[arg-type]

    try:
        # 400 unknown method
        r_unk = await worker.handle_request(
            MachineRpcRequest.model_construct(request_id="r1", method="bogus", payload={})  # type: ignore[arg-type]
        )
        assert not r_unk.ok and r_unk.error is not None and r_unk.error.status_code == 400

        # 400 missing required payload field (must map to 400, NOT 500)
        r_miss = await worker.handle_request(
            MachineRpcRequest(request_id="r2", method="read_file", payload={"machine_id": "m1"})
        )
        assert not r_miss.ok and r_miss.error is not None and r_miss.error.status_code == 400

        # 400 invalid base64 on upload_file
        r_b64 = await worker.handle_request(
            MachineRpcRequest(
                request_id="r3",
                method="upload_file",
                payload={"content_b64": "!!!not-base64!!!"},
            )
        )
        assert not r_b64.ok and r_b64.error is not None and r_b64.error.status_code == 400

        # Create local machine to test 404 & 413
        created = await dispatcher.create_machine(
            resource_group_id="rg1", namespace="ns1", backend_type="local"
        )
        ref = created["machine_ref"]
        mid = created["machine_id"]

        r_413 = await worker.handle_request(
            MachineRpcRequest(
                request_id="r4",
                method="upload_file",
                payload={
                    "machine_id": mid,
                    "machine_ref": ref,
                    "backend_type": "local",
                    "path": "big.bin",
                    "content_b64": base64.b64encode(b"0123456789").decode("ascii"),
                },
            )
        )
        assert not r_413.ok and r_413.error is not None and r_413.error.status_code == 413

        r_404 = await worker.handle_request(
            MachineRpcRequest(
                request_id="r5",
                method="read_file",
                payload={
                    "machine_id": mid,
                    "machine_ref": ref,
                    "backend_type": "local",
                    "path": "missing.txt",
                },
            )
        )
        assert not r_404.ok and r_404.error is not None and r_404.error.status_code == 404

        # 410 MachineLostError and 503 MachineUnavailableError
        fault_created = await dispatcher.create_machine(
            resource_group_id="rg1", namespace="ns1", backend_type="fault"
        )
        r_410 = await worker.handle_request(
            MachineRpcRequest(
                request_id="r6",
                method="exec_machine",
                payload={
                    "machine_id": fault_created["machine_id"],
                    "machine_ref": fault_created["machine_ref"],
                    "backend_type": "fault",
                    "cmd": "lost",
                },
            )
        )
        assert not r_410.ok and r_410.error is not None and r_410.error.status_code == 410

        r_503 = await worker.handle_request(
            MachineRpcRequest(
                request_id="r7",
                method="exec_machine",
                payload={
                    "machine_id": fault_created["machine_id"],
                    "machine_ref": fault_created["machine_ref"],
                    "backend_type": "fault",
                    "cmd": "down",
                },
            )
        )
        assert not r_503.ok and r_503.error is not None and r_503.error.status_code == 503
    finally:
        await ka.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_local_machine_dispatcher_daemon_delegation_and_keep_awake_lease_cleanup() -> (
    None
):
    td_calls: list[tuple[str, Any]] = []

    class _FakeTdClient:
        def __init__(self, endpoint: ControlEndpoint) -> None:
            self.endpoint = endpoint

        async def __aenter__(self) -> _FakeTdClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def list_files(self, path: str) -> list[FileEntry]:
            td_calls.append(("list_files", path))
            return [
                FileEntry(
                    name="app.py",
                    path="app.py",
                    is_dir=False,
                    size=12,
                    mode="0644",
                    mod_time="2026-12-17T00:00:00Z",
                )
            ]

        async def read_file(
            self, path: str, *, offset: int = 0, limit: int | None = None
        ) -> bytes:
            td_calls.append(("read_file", (path, offset, limit)))
            return b"hello-td"

        async def read_file_with_meta(
            self, path: str, *, offset: int = 0, limit: int | None = None
        ) -> Any:
            from kaly.machine.daemon_client import FileReadResult

            td_calls.append(("read_file", (path, offset, limit)))
            return FileReadResult(content=b"hello-td", total_size=8, truncated=False)

        async def write_file(
            self, path: str, data: bytes, *, mkdir: bool = True
        ) -> FileWriteResult:
            td_calls.append(("write_file", (path, data, mkdir)))
            return FileWriteResult(path=path, bytes_written=len(data))

        async def upload_file(
            self, path: str, data: bytes, *, mkdir: bool = True, multipart: bool = True
        ) -> FileWriteResult:
            td_calls.append(("upload_file", (path, data, mkdir, multipart)))
            return FileWriteResult(path=path, bytes_written=len(data))

        async def download_file(self, path: str) -> AsyncIterator[bytes]:
            td_calls.append(("download_file", path))
            yield b"bin-"
            yield b"td"

    class _RemoteTdBackend:
        backend_type = "remote_td"

        def capabilities(
            self,
            *,
            profile: MachineBackendProfile | None = None,
            ownership_mode: Any = None,
        ) -> MachineCapabilities:
            del profile, ownership_mode
            return MachineCapabilities(
                ownership_mode="managed",
                sleep_behavior="ephemeral",
                supports_keep_awake=True,
                files=FilesCapabilitiesProjection(
                    enabled=True, mode="rw", supports_list=True, via="machine_daemon"
                ),
            )

        async def create(self, spec: MachineCreateSpec) -> MachineHandle:
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type="remote_td",
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                sandbox_id="sb-td-1",
            )

        async def exec(
            self, handle: MachineHandle, command: Sequence[str] | str, **_kw: Any
        ) -> ExecResult:
            return ExecResult(exit_code=0, stdout=b"ok", stderr=b"")

        async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
            return MachineInspectResult(
                machine_id=handle.machine_id, backend_type="remote_td", state="running"
            )

        async def get_control_endpoint(
            self, handle: MachineHandle, *, dial_mode: DaemonDialMode | None = None
        ) -> ControlEndpoint:
            return ControlEndpoint(
                control_url="http://127.0.0.1:19000",
                control_token="tok",
                dial_mode="local_uds",
            )

        async def keep_alive(
            self, handle: MachineHandle, *, ttl_seconds: int | None = None
        ) -> None:
            return None

        async def stop_idle(self, handle: MachineHandle) -> bool:
            return True

        async def destroy(self, handle: MachineHandle) -> None:
            return None

    registry = MachineBackendRegistry()
    registry.register(_RemoteTdBackend())
    ka = KeepAwakeManager(max_keep_awake_seconds=300)
    dispatcher = LocalMachineCommandDispatcher(registry=registry, keep_awake_manager=ka)

    try:
        # Create machine with keep_awake_seconds without caller-supplied machine_id.
        created = await dispatcher.create_machine(
            resource_group_id="rg_td",
            namespace="ns_td",
            backend_type="remote_td",
            keep_awake_seconds=120,
        )
        internal_mid = created["machine_id"]
        ref = created["machine_ref"]
        assert ka.get_state(internal_mid) is not None

        with patch("kaly.worker.machine_rpc.MachineDaemonClient", _FakeTdClient):
            ls = await dispatcher.list_files(
                machine_id="db_different_id", machine_ref=ref, backend_type="remote_td", path="."
            )
            assert ls["entries"][0]["name"] == "app.py"
            rd = await dispatcher.read_file(
                machine_id="db_different_id",
                machine_ref=ref,
                backend_type="remote_td",
                path="app.py",
                offset=2,
                limit=4,
            )
            assert rd["content"] == "hello-td"
            wr = await dispatcher.write_file(
                machine_id="db_different_id",
                machine_ref=ref,
                backend_type="remote_td",
                path="a.txt",
                content="hi",
            )
            assert wr["bytes_written"] == 2
            up = await dispatcher.upload_file(
                machine_id="db_different_id",
                machine_ref=ref,
                backend_type="remote_td",
                path="b.bin",
                content=b"\x01\x02",
            )
            assert up["bytes_written"] == 2
            dl = await dispatcher.download_file(
                machine_id="db_different_id",
                machine_ref=ref,
                backend_type="remote_td",
                path="b.bin",
            )
            assert dl["content"] == b"bin-td"

        assert [name for name, _ in td_calls] == [
            "list_files",
            "read_file",
            "write_file",
            "upload_file",
            "download_file",
        ]

        # Retiring under Gateway's different DB machine_id MUST still cancel internal_mid's lease!
        await dispatcher.retire_machine(
            machine_id="db_different_id", machine_ref=ref, backend_type="remote_td"
        )
        assert ka.get_state(internal_mid) is None
    finally:
        await ka.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_local_machine_dispatcher_rejects_path_traversal_and_symlink_escape(
    tmp_path: Path,
) -> None:
    profile = MachineBackendProfile(
        profile_id="local-sec",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    ka = KeepAwakeManager()
    dispatcher = LocalMachineCommandDispatcher(registry=registry, keep_awake_manager=ka)

    handle = await backend.create(
        MachineCreateSpec(
            machine_id="mc_sec_1",
            namespace="ns_sec",
            resource_group_id="rg_sec",
            backend_type="local",
        )
    )
    try:
        ref = handle.to_machine_ref()
        with pytest.raises(GatewayHTTPError) as exc_info:
            await dispatcher.read_file(
                machine_id=handle.machine_id,
                machine_ref=ref,
                backend_type="local",
                path="../../etc/passwd",
            )
        assert exc_info.value.status_code == 403

        assert handle.local_layout is not None
        ws_dir = Path(handle.local_layout["workspace_dir"])
        outside = tmp_path / "secret.txt"
        outside.write_text("top-secret", encoding="utf-8")
        (ws_dir / "escape.link").symlink_to(outside)

        with pytest.raises(GatewayHTTPError) as exc_sym:
            await dispatcher.read_file(
                machine_id=handle.machine_id,
                machine_ref=ref,
                backend_type="local",
                path="escape.link",
            )
        assert exc_sym.value.status_code == 403
    finally:
        await backend.destroy(handle)
        await ka.aclose()
        await backend.aclose()


@pytest.mark.asyncio
async def test_local_machine_dispatcher_restore_snapshot_failure_destroys_machine(
    tmp_path: Path,
) -> None:
    """Injecting restore_snapshot failure MUST compensate by destroying the created Machine."""
    machines_root = tmp_path / "machines"
    profile = MachineBackendProfile(
        profile_id="local-snap-fail",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(machines_root),
    )

    class _FailingSnapshotBackend:
        async def restore_snapshot(
            self,
            *,
            snapshot_ref: str,
            namespace: str,
            dest_dir: str,
        ) -> Any:
            del snapshot_ref, namespace, dest_dir
            raise SnapshotError("corrupt_snapshot_archive")

    failing_snap = _FailingSnapshotBackend()
    runtime = OpenSolMachineRuntime(
        profiles={"local": profile},
        snapshot_backend=failing_snap,  # type: ignore[arg-type]
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    ka = KeepAwakeManager()

    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=ka,
        snapshot_backend=failing_snap,  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(GatewayHTTPError) as exc_info:
            await dispatcher.create_machine(
                resource_group_id="rg_snap_fail",
                namespace="ns_snap_fail",
                backend_type="local",
                resolved_source={
                    "kind": "snapshot",
                    "snapshot_id": "snap_bad",
                    "snapshot_ref": "artifact://bad-snap",
                },
            )
        assert exc_info.value.status_code == 500
        remaining_workspaces = (
            [p for p in machines_root.rglob("workspace") if p.is_dir()]
            if machines_root.exists()
            else []
        )
        assert remaining_workspaces == [], (
            f"Orphaned workspace survived rollback: {remaining_workspaces}"
        )
    finally:
        await ka.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_machine_rpc_worker_semaphore_before_blpop_and_permit_release() -> None:
    """Verify MachineRpcWorker acquires its permit BEFORE BLPOP and releases on errors."""
    rpc1_started = asyncio.Event()
    rpc1_release = asyncio.Event()
    rpc2_done = asyncio.Event()
    blpop_calls = 0
    blpop_while_busy_events: list[int] = []
    busy = False
    pushed_replies: list[tuple[str, str]] = []

    req1 = MachineRpcRequest(
        request_id="req_sem_1",
        method="exec_machine",
        payload={
            "machine_id": "mc_1",
            "machine_ref": "local://x",
            "backend_type": "local",
            "cmd": "echo 1",
        },
    ).model_dump_json()
    req2 = MachineRpcRequest(
        request_id="req_sem_2",
        method="exec_machine",
        payload={
            "machine_id": "mc_1",
            "machine_ref": "local://x",
            "backend_type": "local",
            "cmd": "echo 2",
        },
    ).model_dump_json()

    class _FakeRawRedis:
        async def blpop(self, _keys: Any, **kwargs: Any) -> tuple[str, str] | None:
            nonlocal blpop_calls
            del kwargs
            blpop_calls += 1
            if busy:
                blpop_while_busy_events.append(blpop_calls)
            if blpop_calls == 1:
                return ("kaly:machine_rpc:requests", req1)
            if blpop_calls == 2:
                return None  # Timeout must release permit!
            if blpop_calls == 3:
                raise RuntimeError("transient redis blip")  # Error must release permit!
            if blpop_calls == 4:
                return ("kaly:machine_rpc:requests", req2)
            await asyncio.sleep(0.05)
            return None

        async def rpush(self, key: str, value: str) -> int:
            pushed_replies.append((key, value))
            if "req_sem_2" in key:
                rpc2_done.set()
            return 1

        async def expire(self, _key: str, _ttl: int) -> bool:
            return True

    class _FakeRedisWrapper:
        def __init__(self) -> None:
            self.raw = _FakeRawRedis()

    class _SlowDispatcher:
        async def exec_machine(self, **kwargs: Any) -> dict[str, Any]:
            nonlocal busy
            if kwargs["cmd"] == "echo 1":
                busy = True
                rpc1_started.set()
                try:
                    await rpc1_release.wait()
                finally:
                    busy = False
            return {"exit_code": 0, "stdout": str(kwargs["cmd"]), "stderr": ""}

    worker = MachineRpcWorker(
        redis=_FakeRedisWrapper(),  # type: ignore[arg-type]
        dispatcher=_SlowDispatcher(),  # type: ignore[arg-type]
        max_concurrency=1,
        blpop_timeout_seconds=1,
    )
    worker.start()
    try:
        await asyncio.wait_for(rpc1_started.wait(), timeout=2.0)
        # Give the event loop multiple turns; with max_concurrency=1, BLPOP must NOT be
        # invoked a second time while req1 still holds the sole permit!
        await asyncio.sleep(0.05)
        assert blpop_calls == 1
        assert blpop_while_busy_events == []

        rpc1_release.set()
        # Next iterations hit None timeout (call 2), RuntimeError (call 3), then req2 (call 4)!
        await asyncio.wait_for(rpc2_done.wait(), timeout=3.0)
        assert blpop_while_busy_events == []
        assert any("req_sem_1" in k for k, _ in pushed_replies)
        assert any("req_sem_2" in k for k, _ in pushed_replies)
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_create_worker_runtime_standalone_closes_owned_infra(tmp_path: Path) -> None:
    """Standalone create_worker_runtime disposes internally created DB/Redis but not injected."""
    integration, _ = _make_e2e_integration(tmp_path)

    # 1. Standalone (no database/redis passed): stop() MUST dispose owned Database & RedisClient.
    db_dispose_calls = 0
    redis_close_calls = 0
    orig_db_dispose = Database.dispose
    orig_redis_close = RedisClient.close

    async def _spy_db_dispose(self_db: Database) -> None:
        nonlocal db_dispose_calls
        db_dispose_calls += 1
        await orig_db_dispose(self_db)

    async def _spy_redis_close(self_r: RedisClient) -> None:
        nonlocal redis_close_calls
        redis_close_calls += 1
        await orig_redis_close(self_r)

    with (
        patch.object(Database, "dispose", _spy_db_dispose),
        patch.object(RedisClient, "close", _spy_redis_close),
    ):
        standalone = create_worker_runtime(
            KalySettings(
                mode="worker",
                machine_local_root=str(tmp_path / "machines_standalone"),
            ),
            integration=integration,
            enable_machine_rpc=False,
        )
        assert not standalone.is_stopped
        await standalone.stop()
        assert standalone.is_stopped
    assert db_dispose_calls == 1
    assert redis_close_calls == 1

    # 2. Caller-injected database/redis: stop() MUST NOT dispose caller-owned resources!
    injected_closed_events: list[str] = []
    injected_rt = create_worker_runtime(
        KalySettings(
            mode="worker",
            machine_local_root=str(tmp_path / "machines_injected"),
        ),
        database=_FakeInjectedDb(injected_closed_events),  # type: ignore[arg-type]
        redis=_FakeInjectedRedis(injected_closed_events),  # type: ignore[arg-type]
        integration=integration,
        enable_machine_rpc=False,
    )
    await injected_rt.stop()
    assert injected_rt.is_stopped
    assert injected_closed_events == []


class _FakeInjectedDb:
    def __init__(self, events: list[str] | None = None) -> None:
        self._events = events

    async def dispose(self) -> None:
        if self._events is not None:
            self._events.append("db")


class _FakeInjectedRedis:
    def __init__(self, events: list[str] | None = None) -> None:
        self._events = events

    async def close(self) -> None:
        if self._events is not None:
            self._events.append("redis")


@pytest.mark.asyncio
async def test_composed_artifact_store_unwraps_local_fs_and_preserves_lifecycle(
    tmp_path: Path,
) -> None:
    """Composed ArtifactStore exposing local_fs_store unwraps while closing the wrapper."""
    from kaly.spi.protocols import TombstoneScopeType
    from kaly.transport.context import TunnelContext

    class _ComposedArtifactStoreWrapper:
        def __init__(self, inner: LocalFsArtifactStore | None) -> None:
            self._inner = inner
            self.close_calls = 0

        @property
        def local_fs_store(self) -> LocalFsArtifactStore | None:
            return self._inner

        async def issue_upload_url(
            self, *, namespace: str, resource_group_id: str, filename: str, mime: str
        ) -> Mapping[str, str]:
            assert self._inner is not None
            return await self._inner.issue_upload_url(
                namespace=namespace,
                resource_group_id=resource_group_id,
                filename=filename,
                mime=mime,
            )

        async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
            assert self._inner is not None
            return await self._inner.issue_download_url(
                namespace=namespace, artifact_uri=artifact_uri
            )

        async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
            if self._inner is not None:
                await self._inner.purge_scope(scope_type=scope_type, scope_id=scope_id)

        async def aclose(self) -> None:
            self.close_calls += 1

    inner_local = LocalFsArtifactStore(
        data_dir=tmp_path / "composed_artifacts",
        base_url="http://gw.test",
        signing_secret="composed-test-signing-secret",
    )
    wrapper = _ComposedArtifactStoreWrapper(inner_local)
    base_integration, _ = _make_e2e_integration(tmp_path)
    composed_integration = dataclasses.replace(
        base_integration, name="composed-local", artifact_store=wrapper
    )

    # 1. Gateway create_app unwraps local_fs_store for /v3/artifacts/blob/{token} while
    #    keeping app.state.integration.artifact_store pointing to the original wrapper.
    gw_app = create_app(
        KalySettings(mode="gateway"),
        database=_FakeInjectedDb(),  # type: ignore[arg-type]
        redis=_FakeInjectedRedis(),  # type: ignore[arg-type]
        integration=composed_integration,
    )
    assert gw_app.state.integration.artifact_store is wrapper

    upload_desc = await wrapper.issue_upload_url(
        namespace="ns_wrap",
        resource_group_id="rg_wrap",
        filename="snap.tar.zst",
        mime="application/zstd",
    )
    transport = httpx.ASGITransport(app=gw_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
        put_resp = await client.put(
            f"/v3/artifacts/blob/{upload_desc['token']}",
            content=b"composed-blob-bytes",
            headers={"Content-Type": "application/zstd"},
        )
        assert put_resp.status_code == 201, put_resp.text

        dl_url = await wrapper.issue_download_url(
            namespace="ns_wrap", artifact_uri=upload_desc["artifact_uri"]
        )
        dl_path = dl_url.removeprefix("http://gw.test")
        get_resp = await client.get(dl_path)
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.content == b"composed-blob-bytes"

    # 2. Worker create_worker_runtime unwraps local_fs_store across all Worker consumers
    #    (machine_dispatcher, snapshot_backend, tool_executor, oar_driver) AND retains the
    #    original wrapper on owned _RuntimeInfra so stop() calls wrapper.aclose().
    snap_id = upload_desc["artifact_uri"].removeprefix("artifact://")
    src_dir = tmp_path / "snap_src"
    src_dir.mkdir()
    (src_dir / "hello.txt").write_text("unwrapped-local-fs", encoding="utf-8")
    dst_dir = tmp_path / "snap_dst"
    dst_dir.mkdir()

    with patch("kaly.app.load_integration", return_value=composed_integration):
        rt = create_worker_runtime(
            KalySettings(
                mode="worker",
                machine_local_root=str(tmp_path / "machines_composed"),
            ),
            database=_FakeInjectedDb(),  # type: ignore[arg-type]
            redis=_FakeInjectedRedis(),  # type: ignore[arg-type]
            enable_machine_rpc=False,
        )
        # 2a. machine_dispatcher.delete_snapshot uses direct LocalFsArtifactStore.
        del_res = await rt.machine_dispatcher.delete_snapshot(
            snapshot_id=snap_id, namespace="ns_wrap"
        )
        assert del_res == {
            "snapshot_id": snap_id,
            "deleted": True,
            "supported": True,
            "already_missing": False,
        }

        # 2b. snapshot_backend creates & restores directly via local FS (base_url is unreachable).
        snap_meta = await rt.snapshot_backend.create_snapshot(
            source_dir=str(src_dir),
            namespace="ns_wrap",
            resource_group_id="rg_wrap",
            machine_id="mc_wrap",
        )
        await rt.snapshot_backend.restore_snapshot(
            snapshot_ref=snap_meta.snapshot_ref,
            namespace="ns_wrap",
            dest_dir=str(dst_dir),
        )
        assert (dst_dir / "hello.txt").read_text(encoding="utf-8") == "unwrapped-local-fs"

        # 2c. tool_executor uploads & downloads artifacts via direct local FS (no HTTP to gw.test).
        tool_ctx = TunnelContext(
            tunnel_id="tun_wrap",
            namespace="ns_wrap",
            resource_group_id="rg_wrap",
            thread_id="th_wrap",
            machine_id="mc_wrap",
        )
        up_tool = await rt.tool_executor.call_tool(
            tool_ctx,
            "upload_artifact",
            {"filename": "note.txt", "content": "tool-local-fs-ok"},
        )
        dl_tool = await rt.tool_executor.call_tool(
            tool_ctx,
            "download_artifact",
            {"artifact_uri": up_tool["artifact_uri"]},
        )
        assert dl_tool["content"] == "tool-local-fs-ok"

        # 2d. oar_driver's ArtifactsProxyApp received the unwrapped LocalFsArtifactStore.
        assert rt.oar_driver._artifacts_app._store is inner_local

        assert wrapper.close_calls == 0
        await rt.stop()
    assert wrapper.close_calls == 1

    # 3. Non-local wrapper (local_fs_store is None, e.g. S3) stays unwrapped -> 404 on blob route.
    s3_like_wrapper = _ComposedArtifactStoreWrapper(None)
    s3_integration = dataclasses.replace(
        base_integration, name="composed-s3", artifact_store=s3_like_wrapper
    )
    gw_s3 = create_app(
        KalySettings(mode="gateway"),
        database=_FakeInjectedDb(),  # type: ignore[arg-type]
        redis=_FakeInjectedRedis(),  # type: ignore[arg-type]
        integration=s3_integration,
    )
    assert gw_s3.state.integration.artifact_store is s3_like_wrapper
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw_s3), base_url="http://gw.test"
    ) as client:
        resp_404 = await client.get("/v3/artifacts/blob/any-token")
        assert resp_404.status_code == 404
        assert resp_404.json()["code"] == "not_found"

    with patch("kaly.app.load_integration", return_value=s3_integration):
        s3_rt = create_worker_runtime(
            KalySettings(
                mode="worker",
                machine_local_root=str(tmp_path / "machines_composed_s3"),
            ),
            database=_FakeInjectedDb(),  # type: ignore[arg-type]
            redis=_FakeInjectedRedis(),  # type: ignore[arg-type]
            enable_machine_rpc=False,
        )
        s3_del = await s3_rt.machine_dispatcher.delete_snapshot(
            snapshot_id=snap_id, namespace="ns_wrap"
        )
        assert s3_del["deleted"] is False
        assert s3_del["supported"] is False
        await s3_rt.stop()
    assert s3_like_wrapper.close_calls == 1


# ---------------------------------------------------------------------------
# 7. Split-Mode Gateway <-> Redis RPC <-> Worker MachineRpcWorker Full E2E
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_split_mode_gateway_redis_rpc_worker_full_machine_lifecycle(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    integration, _ = _make_e2e_integration(tmp_path)
    profile = MachineBackendProfile(
        profile_id="local-split-rpc",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    snapshot_backend = PortableSnapshotBackend(integration.artifact_store)
    runtime = OpenSolMachineRuntime(
        profiles={"local": profile},
        snapshot_backend=snapshot_backend,
        artifact_store=integration.artifact_store,
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)

    local_dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snapshot_backend,
        artifact_store=integration.artifact_store,
        database=pg_database,
    )
    rpc_worker = MachineRpcWorker(
        redis=redis_client,
        dispatcher=local_dispatcher,
        max_concurrency=4,
        blpop_timeout_seconds=0.1,
    )
    maintenance = LeaderMaintenanceRunner(
        database=pg_database,
        registry=registry,
        keep_awake_manager=keep_awake,
        redis=redis_client,
        artifact_store=integration.artifact_store,
    )

    gw_settings = KalySettings(mode="gateway")
    gw_app = create_app(
        gw_settings,
        database=pg_database,
        redis=redis_client,
        integration=integration,
    )
    assert gw_app.state.worker_runtime is None

    rpc_worker.start()
    try:
        transport = httpx.ASGITransport(app=gw_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.local") as client:
            r_hz = await client.get("/healthz")
            assert r_hz.status_code == 200
            assert r_hz.json()["mode"] == "gateway"

            r_rz = await client.get("/readyz")
            assert r_rz.status_code == 200

            r_met = await client.get("/metrics")
            assert r_met.status_code == 200
            assert "kaly_" in r_met.text

            r_rg = await client.post("/v3/resource-groups", json={"namespace": "ns_rpc"})
            assert r_rg.status_code == 201
            rg_id = r_rg.json()["resource_group_id"]

            r_mc = await client.post(
                f"/v3/resource-groups/{rg_id}/machines",
                json={"backend_type": "local"},
            )
            assert r_mc.status_code == 201, r_mc.text
            machine_id = r_mc.json()["machine_id"]

            r_exec = await client.post(
                f"/v3/machines/{machine_id}/exec",
                json={"cmd": ["sh", "-c", "printf 'hello-from-rpc'"]},
            )
            assert r_exec.status_code == 200, r_exec.text
            assert r_exec.json()["exit_code"] == 0
            assert r_exec.json()["stdout"] == "hello-from-rpc"

            r_wr = await client.post(
                f"/v3/machines/{machine_id}/files/write",
                json={"path": "sub/hello.txt", "content": "line1\nline2\nline3\n"},
            )
            assert r_wr.status_code == 200, r_wr.text

            r_rd = await client.post(
                f"/v3/machines/{machine_id}/files/read",
                json={"path": "sub/hello.txt", "offset": 6, "limit": 5},
            )
            assert r_rd.status_code == 200, r_rd.text
            assert r_rd.json()["content"] == "line2"

            # Daemonless local profile (mode="none") honestly reports files/list unsupported.
            r_ls = await client.post(
                f"/v3/machines/{machine_id}/files/list",
                json={"path": "sub"},
            )
            assert r_ls.status_code == 400, r_ls.text
            assert r_ls.json()["code"] == "unsupported"

            raw_binary = bytes([0x00, 0xFF, 0x10, 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A])
            r_up = await client.post(
                f"/v3/machines/{machine_id}/files/upload",
                params={"path": "bin/payload.bin"},
                content=raw_binary,
                headers={"Content-Type": "application/octet-stream"},
            )
            assert r_up.status_code == 200, r_up.text
            assert r_up.json()["bytes_written"] == len(raw_binary)

            r_dl = await client.post(
                f"/v3/machines/{machine_id}/files/download",
                json={"path": "bin/payload.bin"},
            )
            assert r_dl.status_code == 200, r_dl.text
            assert r_dl.content == raw_binary

            r_bad = await client.post(
                f"/v3/machines/{machine_id}/files/read",
                json={"path": "../../../etc/passwd"},
            )
            assert r_bad.status_code == 403

            r_ka = await client.post(
                f"/v3/machines/{machine_id}/keep-awake",
                json={"duration_seconds": 120},
            )
            assert r_ka.status_code == 200, r_ka.text

            r_snap = await client.post(
                f"/v3/machines/{machine_id}/snapshots",
                json={"label": "v1"},
            )
            assert r_snap.status_code == 201, r_snap.text
            snap_id: str = r_snap.json()["snapshot_id"]
            assert snap_id.startswith("snap_")
            assert r_snap.json()["actual_fidelity"] == "filesystem_only"

            # Restore logical snapshot into a second Machine via unified source and verify!
            r_mc2 = await client.post(
                f"/v3/resource-groups/{rg_id}/machines",
                json={
                    "backend_type": "local",
                    "source": {"kind": "snapshot", "snapshot_id": snap_id},
                },
            )
            assert r_mc2.status_code == 201, r_mc2.text
            machine_id_2 = r_mc2.json()["machine_id"]
            assert r_mc2.json()["base_snapshot_id"] == snap_id
            r_rd2 = await client.post(
                f"/v3/machines/{machine_id_2}/files/read",
                json={"path": "sub/hello.txt"},
            )
            assert r_rd2.status_code == 200, r_rd2.text
            assert r_rd2.json()["content"] == "line1\nline2\nline3\n"
            r_ret2 = await client.post(
                f"/v3/machines/{machine_id_2}/retire",
                json={"reason": "restore_verified"},
            )
            assert r_ret2.status_code == 200

            # Also verify POST /v3/machines/{machine_id}/fork live fork!
            r_fork = await client.post(
                f"/v3/machines/{machine_id}/fork",
                json={"fidelity": "filesystem_only"},
            )
            assert r_fork.status_code == 201, r_fork.text
            fork_id = r_fork.json()["machine_id"]
            assert r_fork.json()["parent_machine_id"] == machine_id
            assert r_fork.json()["actual_fidelity"] == "filesystem_only"
            r_rd_fork = await client.post(
                f"/v3/machines/{fork_id}/files/read",
                json={"path": "sub/hello.txt"},
            )
            assert r_rd_fork.status_code == 200
            assert r_rd_fork.json()["content"] == "line1\nline2\nline3\n"
            assert (await client.post(f"/v3/machines/{fork_id}/retire", json={})).status_code == 200

            r_del_snap = await client.delete(f"/v3/snapshots/{snap_id}")
            assert r_del_snap.status_code == 200, r_del_snap.text
            assert r_del_snap.json()["deleted"] is True

            r_ret = await client.post(
                f"/v3/machines/{machine_id}/retire",
                json={"reason": "done"},
            )
            assert r_ret.status_code == 200, r_ret.text
            assert r_ret.json()["status"] == "retired"

            gc_res = await maintenance.run_machine_and_tombstone_gc_once()
            assert machine_id in gc_res.destroyed_machine_ids
            assert machine_id_2 in gc_res.destroyed_machine_ids

            r_get = await client.get(f"/v3/machines/{machine_id}")
            assert r_get.status_code == 200
            assert r_get.json()["status"] == "destroyed"
    finally:
        await rpc_worker.stop()
        await maintenance.stop()
        await snapshot_backend.aclose()
        await keep_awake.aclose()
        await registry.aclose()


# ---------------------------------------------------------------------------
# 8. Runtime Mode Smoke Tests: worker (zero TCP ports + RPC + turn) & all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_mode_zero_listening_tcp_ports_health_file_rpc_and_turn(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    integration, _ = _make_e2e_integration(tmp_path)
    health_file = tmp_path / "health" / "worker.heartbeat"
    worker_settings = KalySettings(
        mode="worker",
        worker_id="wk-smoke-1",
        worker_concurrency=2,
        worker_poll_interval_seconds=0.05,
        worker_drain_grace_seconds=0.5,
        worker_health_file=str(health_file),
        machine_local_root=str(tmp_path / "machines"),
    )

    before_listening = _listening_tcp_socket_inodes_for_pid(os.getpid())
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(
        run_worker(
            worker_settings,
            stop_event=stop_event,
            database=pg_database,
            redis=redis_client,
            integration=integration,
            install_signal_handlers=False,
        )
    )
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while not health_file.is_file():
            if asyncio.get_running_loop().time() >= deadline:
                pytest.fail("Worker did not write worker_health_file within timeout")
            await asyncio.sleep(0.05)

        during_listening = _listening_tcp_socket_inodes_for_pid(os.getpid())
        assert during_listening == before_listening

        hb_text = health_file.read_text(encoding="ascii").strip()
        assert datetime.fromisoformat(hb_text).tzinfo is not None

        # Exercise REAL Machine RPC against the portless run_worker process!
        async with pg_database.session() as session:
            rg_rpc = await repositories.create_resource_group(session, namespace="ns_wk_rpc")
            await session.commit()
        rpc_client = RedisMachineCommandDispatcher(redis_client)
        created = await rpc_client.create_machine(
            resource_group_id=rg_rpc.resource_group_id,
            namespace="ns_wk_rpc",
            backend_type="local",
        )
        async with pg_database.session() as session:
            await repositories.create_machine(
                session,
                resource_group_id=rg_rpc.resource_group_id,
                backend_type="local",
                machine_ref=created["machine_ref"],
                machine_id=created["machine_id"],
            )
            await session.commit()
        exec_res = await rpc_client.exec_machine(
            machine_id=created["machine_id"],
            machine_ref=created["machine_ref"],
            backend_type="local",
            cmd=["sh", "-c", "printf 'worker-rpc-ok'"],
        )
        assert exec_res["exit_code"] == 0
        assert exec_res["stdout"] == "worker-rpc-ok"
        await rpc_client.retire_machine(
            machine_id=created["machine_id"],
            machine_ref=created["machine_ref"],
            backend_type="local",
        )

        # Exercise REAL Thread turn claimed & executed by run_worker's WorkerPool!
        from kaly.channel_switchboard import build_switchboard_channel_stack
        from kaly.egress.router import ActorRef, DeliverInput, MessageContent

        router = build_switchboard_channel_stack(redis=redis_client).router
        async with pg_database.session() as session:
            rg = await repositories.create_resource_group(session, namespace="ns_wk_turn")
            ch = await repositories.create_channel(
                session,
                resource_group_id=rg.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(
                        actor_kind="external_actor", actor_id="user_wk", role="member"
                    )
                ],
            )
            th = await repositories.create_thread(
                session,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch.channel_id)
                ],
            )
            dlv = await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_wk"),
                    to=[f"thread:{th.thread_id}"],
                    content=MessageContent(text="Run inside portless worker!"),
                ),
            )
            await session.commit()
        await router.publish_notifications(dlv)

        reply_text: str | None = None
        turn_deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < turn_deadline:
            async with pg_database.session() as session:
                msgs = await repositories.list_channel_messages(session, ch.channel_id, after_seq=0)
                for m in msgs:
                    if m.from_id == th.thread_id:
                        reply_text = m.body_text
                        break
            if reply_text is not None:
                break
            await asyncio.sleep(0.05)
        assert reply_text == "E2E ALL-MODE REPLY!"
    finally:
        stop_event.set()
        await asyncio.wait_for(worker_task, timeout=5.0)


@pytest.mark.asyncio
async def test_all_mode_end_to_end_http_deliver_in_process_worker_and_shutdown(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    integration, metrics = _make_e2e_integration(tmp_path)
    all_settings = KalySettings(
        mode="all",
        worker_id="wk-all-1",
        worker_concurrency=2,
        worker_poll_interval_seconds=0.05,
        worker_drain_grace_seconds=1.0,
        machine_local_root=str(tmp_path / "machines"),
    )
    app = create_app(
        all_settings,
        database=pg_database,
        redis=redis_client,
        integration=integration,
    )

    assert app.state.worker_runtime is not None
    assert app.state.worker_runtime.machine_rpc_worker is None
    assert app.state.metrics is metrics

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://all.local") as client:
            assert (await client.get("/healthz")).json()["mode"] == "all"
            assert (await client.get("/readyz")).status_code == 200

            rg_id = (await client.post("/v3/resource-groups", json={"namespace": "ns_all"})).json()[
                "resource_group_id"
            ]

            # Direct in-process Machine create + exec (no Redis RPC BLPOP loop in mode="all").
            r_mc = await client.post(
                f"/v3/resource-groups/{rg_id}/machines",
                json={"backend_type": "local"},
            )
            assert r_mc.status_code == 201, r_mc.text
            mc_id = r_mc.json()["machine_id"]
            r_ex = await client.post(
                f"/v3/machines/{mc_id}/exec",
                json={"cmd": ["sh", "-c", "printf 'direct-all-ok'"]},
            )
            assert r_ex.status_code == 200, r_ex.text
            assert r_ex.json()["stdout"] == "direct-all-ok"
            await client.post(f"/v3/machines/{mc_id}/retire", json={"reason": "done"})

            ch_id = (
                await client.post(
                    "/v3/channels",
                    json={
                        "resource_group_id": rg_id,
                        "members": [
                            {
                                "actor_kind": "external_actor",
                                "actor_id": "user_e2e",
                                "role": "member",
                            }
                        ],
                    },
                )
            ).json()["channel_id"]
            th_id = (
                await client.post(
                    "/v3/threads",
                    json={
                        "resource_group_id": rg_id,
                        "channel_memberships": [{"channel_id": ch_id}],
                    },
                )
            ).json()["thread_id"]

            r_deliv = await client.post(
                f"/v3/member/channels/{ch_id}/messages",
                headers={"X-Kaly-Member": "external_actor:user_e2e", "X-Kaly-Namespace": "ns_all"},
                json={
                    "to": [f"thread:{th_id}"],
                    "content": "Say hello from mode=all!",
                },
            )
            assert r_deliv.status_code in (200, 201), r_deliv.text

            reply_content: str | None = None
            deadline = asyncio.get_running_loop().time() + 10.0
            while asyncio.get_running_loop().time() < deadline:
                r_msgs = await client.get(f"/v3/channels/{ch_id}/messages")
                assert r_msgs.status_code == 200
                for msg in r_msgs.json()["messages"]:
                    if msg.get("from", {}).get("id") == th_id:
                        reply_content = msg.get("content", {}).get("text")
                        break
                if reply_content is not None:
                    break
                await asyncio.sleep(0.05)

            assert reply_content == "E2E ALL-MODE REPLY!"

            r_metrics = await client.get("/metrics")
            assert r_metrics.status_code == 200
            assert "kaly_worker_active_leases" in r_metrics.text

    assert app.state.worker_runtime.is_stopped is True
    async with pg_database.session() as session:
        th = await repositories.get_thread(session, th_id)
        assert th is not None
        assert th.status == "idle"
        assert th.lease_owner is None
