"""Unit & integration tests for unified MachineBackend models, registry, and OpenSolMachineRuntime.

Covers the complete Machine + OpenSOL unification design:
- Three-part orthogonal ``MachineBackendProfile`` + ``DaemonDialConfig`` (zero Landlock)
- OpenSOL ``list_backends()`` & zero-I/O ``inspect_capabilities()`` against the real compiled
  ``opensol`` extension as well as contract-faithful fake SDK modules
- Generic ``OpenSolMachineRuntime`` (zero vendor enums / zero hand-written CLI fallbacks)
- Pooled ``AsyncBackend`` cache + full profile/pool eviction on credential rotation & revocation
- Stopped-on-create sandbox startup on ``create()`` & native ``fork_machine()``
- ``MachineLease`` transparent wake + O5 ``expires_at``-aware O1 ``set_timeout`` keepalive
  (never shortening active ``keep_awake`` leases) + ephemeral heartbeat & ``has_active_lease()``
- ``managed`` vs ``attached`` ownership lifecycle and honest error mapping
  (``MachineLostError`` vs ``MachineUnavailableError``, signal-killed ``exec()``, non-sandbox 404)
- Daemon dial modes (``local_uds``, ``direct_http``, ``opensol_expose`` via O2 ``expose_port``,
  ``ssh_forward``, ``none``) with real ``GET /v1/capabilities`` introspection
- Unified ``fork_machine`` & ``create_snapshot`` with honest ``ForkFidelity`` fail-closed 400,
  ``GET /v1/state -> 409 MachineBusyError``, post-fork/restore ``POST /v1/reset-ephemeral``
  (real Go wire schema), remote Path B archive fork + rollback, and ``snapshots.py`` tar hygiene
- Layered file transfer (daemonless O4 ``transfer`` ``download_file`` / ``upload_file``,
  ``ro`` enforcement, ``413`` size cap, sanitized ``Content-Disposition``)
- Layer-3 ``process_operation`` dispatch against both contract-faithful fakes and the real
  compiled ``opensol`` extension (``local`` + ``tmux``)
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import ssl
import tarfile
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import opensol as real_opensol
import pytest
import zstandard as zstd

from kaly.machine import (
    ControlEndpoint,
    DaemonDialConfig,
    KeepAwakeManager,
    MachineBackendProfile,
    MachineBackendRegistry,
    MachineBusyError,
    MachineCapabilities,
    MachineConfigError,
    MachineCreateSpec,
    MachineDaemonError,
    MachineHandle,
    MachineLostError,
    MachineSourceFromSnapshot,
    MachineUnavailableError,
    MachineUnsupportedError,
    OpenSolMachineRuntime,
    PortableSnapshotBackend,
    create_default_registry,
    project_machine_capabilities,
    project_sleep_behavior,
)
from kaly.machine.snapshots import sanitize_tar_bytes
from kaly.spi.standalone import LocalFsArtifactStore

# ---------------------------------------------------------------------------
# Contract-Faithful Fake OpenSOL Module (exact PyO3 capabilities.py & _native.pyi)
# ---------------------------------------------------------------------------


class _FakeSdkError(Exception):
    pass


class _FakeNotFoundError(_FakeSdkError):
    pass


class _FakeConflictError(_FakeSdkError):
    pass


class _FakePermissionError(_FakeSdkError):
    pass


class _FakeTransportError(_FakeSdkError):
    pass


class _FakeTimeoutError(_FakeSdkError):
    pass


class _FakeInvalidArgumentError(_FakeSdkError):
    pass


class _FakeUnsupportedError(_FakeSdkError):
    pass


class _FakeBackendError(_FakeSdkError):
    pass


@dataclass
class _FakeSandboxRef:
    backend: str
    id: str


@dataclass
class _FakeProcessRef:
    backend: str
    id: str
    pty: bool | None = None


@dataclass
class _FakeExitStatus:
    code: int | None = 0
    signal: int | None = None

    @property
    def success(self) -> bool:
        return self.code == 0 and self.signal is None


@dataclass
class _FakeProcessOutcome:
    exit: _FakeExitStatus | None = None
    native_result: str | None = None


@dataclass
class _FakeProcessInfo:
    process: _FakeProcessRef
    state: str
    native_state: str = ""
    outcome: _FakeProcessOutcome | None = None


@dataclass
class _FakeOutputCursor:
    value: str

    def __str__(self) -> str:
        return self.value


@dataclass
class _FakeTerminalCursor:
    value: str

    def __str__(self) -> str:
        return self.value


@dataclass
class _FakeOutputChunk:
    channel: str
    data: bytes


@dataclass
class _FakeOutputPage:
    chunks: list[_FakeOutputChunk]
    before: _FakeOutputCursor | None = None
    after: _FakeOutputCursor | None = None
    at_head: bool | None = True
    at_tail: bool = True


@dataclass
class _FakeTerminalScreen:
    cols: int
    rows: int
    lines: list[str]


@dataclass
class _FakeTerminalPage:
    lines: list[str]
    before: _FakeTerminalCursor | None = None
    after: _FakeTerminalCursor | None = None
    at_head: bool | None = True
    at_tail: bool = True


@dataclass
class _FakeExposedEndpoint:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    tls_ca: str | None = None


@dataclass
class _FakeSandboxInfo:
    sandbox: _FakeSandboxRef
    state: str
    name: str | None = None
    native_state: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    expires_at: str | None = None
    idle_timeout_seconds: int | None = None


@dataclass
class _FakeExecResult:
    stdout: bytes
    stderr: bytes
    exit_code: int | None = 0
    signal: int | None = None
    truncated: bool = False

    @property
    def exit(self) -> _FakeExitStatus:
        return _FakeExitStatus(code=self.exit_code, signal=self.signal)

    @property
    def success(self) -> bool:
        return self.exit_code == 0 and self.signal is None


class _FakeAsyncByteStream:
    """AsyncByteStream-compatible async iterator with ``aclose()``."""

    def __init__(self, payload: bytes, chunk_size: int = 1024) -> None:
        self._payload = payload
        self._chunk_size = chunk_size
        self._offset = 0
        self.closed = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        if self.closed or self._offset >= len(self._payload):
            raise StopAsyncIteration
        end = min(len(self._payload), self._offset + self._chunk_size)
        chunk = self._payload[self._offset : end]
        self._offset = end
        return chunk

    async def aclose(self) -> None:
        self.closed = True


class _FakeBackendConfig:
    def __init__(self, backend: str, config: dict[str, Any], full_caps: dict[str, Any]) -> None:
        self.backend = backend
        self.config = dict(config)
        self._full_caps = dict(full_caps)

    def capabilities(self) -> dict[str, Any]:
        return dict(self._full_caps)

    def inspect_capabilities(self) -> dict[str, Any]:
        return dict(self._full_caps)


class _FakeSandboxSpec:
    def __init__(self, backend: str, spec: dict[str, Any]) -> None:
        self.backend = backend
        self.spec = dict(spec)


def _make_raw_tar(files: Mapping[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _FakeOpenSolModule:
    """Contract-faithful mock matching OpenSOL's exact O1-O6 PyO3 API surface."""

    SdkError = _FakeSdkError
    OpenSolError = _FakeSdkError
    NotFoundError = _FakeNotFoundError
    ConflictError = _FakeConflictError
    PermissionError = _FakePermissionError
    TransportError = _FakeTransportError
    TimeoutError = _FakeTimeoutError
    InvalidArgumentError = _FakeInvalidArgumentError
    UnsupportedError = _FakeUnsupportedError
    BackendError = _FakeBackendError
    SandboxRef = _FakeSandboxRef
    ProcessRef = _FakeProcessRef
    OutputCursor = _FakeOutputCursor
    TerminalCursor = _FakeTerminalCursor

    def __init__(self, descriptors: dict[str, dict[str, Any]]) -> None:
        self.descriptors = descriptors
        self.backend_creations: list[tuple[str, dict[str, Any]]] = []
        self.sandboxes: dict[tuple[str, str], dict[str, Any]] = {}
        self.files_by_sandbox: dict[tuple[str, str], dict[str, bytes]] = {}
        self.set_timeout_calls: list[tuple[str, float]] = []
        self.start_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.destroy_calls: list[str] = []
        self.fork_calls: list[tuple[str, dict[str, Any]]] = []
        self.expose_port_calls: list[tuple[str, int]] = []
        self.exec_calls: list[dict[str, Any]] = []
        self.process_calls: list[tuple[str, dict[str, Any]]] = []
        self.exec_handler: Callable[[dict[str, Any]], _FakeExecResult] | None = None
        self.expose_handler: Callable[[str, int], _FakeExposedEndpoint] | None = None
        self.import_archive_error: Exception | None = None
        self.initial_state_by_backend: dict[str, str] = {}
        self.create_error_by_backend: dict[str, Exception] = {}
        self.open_connection_error_by_backend: dict[str, Exception] = {}
        self.live_connection_caps_override: dict[str, Any] | None = None
        self.start_error_by_backend: dict[str, Exception] = {}
        self.destroy_error_by_sid: dict[str, list[Exception]] = {}
        self.inspect_states_by_sid: dict[str, list[str]] = {}
        self.wait_error: Exception | None = None
        self.signal_error: Exception | None = None
        self.created_specs: list[dict[str, Any]] = []
        self.next_spawn_pid: str | None = None
        self.proc_inspect_hook: Callable[[str], Any] | None = None
        self.proc_wait_hook: Callable[[str], Any] | None = None
        self.proc_kill_hook: Callable[[str], Any] | None = None
        self._next_id = 0

        module = self

        class BackendConfig:
            @staticmethod
            def from_dict(payload: dict[str, Any]) -> _FakeBackendConfig:
                name = str(payload.get("backend") or "")
                if name not in module.descriptors:
                    raise _FakeInvalidArgumentError(f"Unknown backend '{name}'")
                desc = module.descriptors[name]
                full_caps = {
                    "backend_name": name,
                    "backend": dict(desc.get("capabilities") or {}),
                    "sandbox_manager": desc.get("sandbox_manager"),
                    "connection": desc.get("connection"),
                    "process_manager": desc.get("process_manager"),
                }
                return _FakeBackendConfig(name, dict(payload.get("config") or {}), full_caps)

        class SandboxSpec:
            @staticmethod
            def from_dict(payload: dict[str, Any]) -> _FakeSandboxSpec:
                name = str(payload.get("backend") or "")
                return _FakeSandboxSpec(name, dict(payload.get("spec") or {}))

        class AsyncBackend:
            def __init__(self, cfg: _FakeBackendConfig) -> None:
                self.cfg = cfg
                self.backend = cfg.backend
                module.backend_creations.append((cfg.backend, dict(cfg.config)))

        class _FakeSandboxHandle:
            def __init__(self, backend_name: str, sid: str) -> None:
                self._backend_name = backend_name
                self._sid = sid
                self.ref = _FakeSandboxRef(backend_name, sid)

            def _record(self) -> dict[str, Any]:
                rec = module.sandboxes.get((self._backend_name, self._sid))
                if rec is None:
                    raise _FakeNotFoundError(f"sandbox {self._sid} not found")
                return rec

            async def inspect(self) -> _FakeSandboxInfo:
                rec = self._record()
                seq = module.inspect_states_by_sid.get(self._sid)
                if seq:
                    rec["state"] = seq.pop(0)
                return _FakeSandboxInfo(
                    sandbox=_FakeSandboxRef(self._backend_name, self._sid),
                    state=rec["state"],
                    native_state=rec["state"],
                    labels=dict(rec.get("labels") or {}),
                    expires_at=rec.get("expires_at"),
                    idle_timeout_seconds=rec.get("idle_timeout_seconds"),
                )

            async def start(self) -> None:
                rec = self._record()
                module.start_calls.append(self._sid)
                err = module.start_error_by_backend.get(self._backend_name)
                if err is not None:
                    raise err
                rec["state"] = "running"

            async def stop(self) -> None:
                rec = self._record()
                module.stop_calls.append(self._sid)
                rec["state"] = "stopped"

            async def delete(self) -> None:
                self._record()
                errs = module.destroy_error_by_sid.get(self._sid)
                if errs:
                    raise errs.pop(0)
                module.destroy_calls.append(self._sid)
                module.sandboxes.pop((self._backend_name, self._sid), None)

            async def set_timeout(self, timeout_seconds: float) -> None:
                rec = self._record()
                module.set_timeout_calls.append((self._sid, float(timeout_seconds)))
                rec["expires_at"] = (
                    datetime.now(UTC) + timedelta(seconds=float(timeout_seconds))
                ).isoformat()

            async def expose_port(self, port: int) -> _FakeExposedEndpoint:
                self._record()
                module.expose_port_calls.append((self._sid, port))
                if module.expose_handler is not None:
                    return module.expose_handler(self._sid, port)
                return _FakeExposedEndpoint(
                    url=f"https://{port}-{self._sid}.sandbox.test",
                    headers={"X-Sandbox-Route": self._sid},
                    tls_ca=None,
                )

            async def fork(self) -> _FakeSandboxHandle:
                src_rec = self._record()
                module.fork_calls.append((self._sid, {}))
                module._next_id += 1
                new_id = f"{self._backend_name}_fork_{module._next_id}"
                init_state = module.initial_state_by_backend.get(self._backend_name, "running")
                module.sandboxes[(self._backend_name, new_id)] = {
                    "state": init_state,
                    "labels": dict(src_rec.get("labels") or {}),
                }
                src_files = module.files_by_sandbox.get((self._backend_name, self._sid), {})
                module.files_by_sandbox[(self._backend_name, new_id)] = dict(src_files)
                return _FakeSandboxHandle(self._backend_name, new_id)

        class AsyncSandboxManager:
            def __init__(self, backend: AsyncBackend) -> None:
                self._backend = backend

            def _make_handle(self, backend_name: str, sid: str) -> _FakeSandboxHandle:
                return _FakeSandboxHandle(backend_name, sid)

            async def create(self, spec: _FakeSandboxSpec) -> _FakeSandboxHandle:
                err = module.create_error_by_backend.get(self._backend.backend)
                if err is not None:
                    raise err
                module._next_id += 1
                sid = f"{self._backend.backend}_sbx_{module._next_id}"
                init_state = module.initial_state_by_backend.get(self._backend.backend, "running")
                module.sandboxes[(self._backend.backend, sid)] = {
                    "state": init_state,
                    "labels": dict(spec.spec.get("labels") or {}),
                    "spec": dict(spec.spec),
                }
                module.created_specs.append(dict(spec.spec))
                module.files_by_sandbox.setdefault((self._backend.backend, sid), {})
                return self._make_handle(self._backend.backend, sid)

            def get(self, ref: _FakeSandboxRef) -> _FakeSandboxHandle:
                assert isinstance(ref, _FakeSandboxRef)
                return self._make_handle(ref.backend, ref.id)

        class AsyncConnection:
            def __init__(
                self, backend: AsyncBackend, *, target: _FakeSandboxRef | None = None
            ) -> None:
                err = module.open_connection_error_by_backend.get(backend.backend)
                if err is not None:
                    raise err
                self._backend = backend
                self._target = target

            def capabilities(self) -> dict[str, Any]:
                if module.live_connection_caps_override is not None:
                    return dict(module.live_connection_caps_override)
                return dict(self._backend.cfg.capabilities().get("connection") or {})

            def _key(self) -> tuple[str, str]:
                return (
                    self._backend.backend,
                    self._target.id if self._target is not None else "host",
                )

            async def exec(self, argv: Sequence[str], **kwargs: Any) -> _FakeExecResult:
                call = {"argv": list(argv), **kwargs}
                module.exec_calls.append(call)
                if module.exec_handler is not None:
                    return module.exec_handler(call)
                return _FakeExecResult(stdout=b"ok", stderr=b"", exit_code=0, truncated=False)

            async def download_file(self, path: str) -> bytes:
                files = module.files_by_sandbox.get(self._key(), {})
                if path not in files:
                    raise _FakeNotFoundError(f"file {path} not found")
                return files[path]

            async def upload_file(self, path: str, data: bytes) -> None:
                module.files_by_sandbox.setdefault(self._key(), {})[path] = data

            async def export_archive(self, path: str) -> _FakeAsyncByteStream:
                del path
                files = module.files_by_sandbox.get(self._key(), {})
                rel_files: dict[str, bytes] = {}
                for k, v in files.items():
                    rel = k.removeprefix("/workspace/").lstrip("/")
                    rel_files[rel] = v
                return _FakeAsyncByteStream(_make_raw_tar(rel_files))

            async def import_archive(self, path: str, stream: Any) -> None:
                if module.import_archive_error is not None:
                    raise module.import_archive_error
                if isinstance(stream, (bytes, bytearray)):
                    tar_bytes = bytes(stream)
                else:
                    chunks = [bytes(c) async for c in stream]
                    tar_bytes = b"".join(chunks)
                base = path.rstrip("/")
                dest = module.files_by_sandbox.setdefault(self._key(), {})
                with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
                    for member in tf.getmembers():
                        if member.isfile():
                            fh = tf.extractfile(member)
                            if fh is not None:
                                dest[f"{base}/{member.name.lstrip('/')}"] = fh.read()

        class _FakeOutput:
            def __init__(self, ref: _FakeProcessRef) -> None:
                self._ref = ref

            async def read(
                self,
                *,
                cursor: _FakeOutputCursor | None = None,
                direction: str = "forward",
                max_bytes: int = 65536,
            ) -> _FakeOutputPage:
                assert cursor is None or isinstance(cursor, _FakeOutputCursor)
                module.process_calls.append(
                    (
                        "output_read",
                        {
                            "process_id": self._ref.id,
                            "cursor": cursor.value if cursor is not None else None,
                            "direction": direction,
                            "max_bytes": max_bytes,
                        },
                    )
                )
                return _FakeOutputPage(
                    chunks=[_FakeOutputChunk(channel="stdout", data=b"hello-proc")],
                    before=_FakeOutputCursor("c0"),
                    after=_FakeOutputCursor("c1"),
                    at_head=True,
                    at_tail=True,
                )

        class _FakeTerminal:
            def __init__(self, ref: _FakeProcessRef) -> None:
                self._ref = ref

            async def screen(self) -> _FakeTerminalScreen:
                module.process_calls.append(("terminal_screen", {"process_id": self._ref.id}))
                return _FakeTerminalScreen(cols=80, rows=24, lines=["$ echo hi", "hi"])

            async def tail(self, *, lines: int = 200) -> _FakeTerminalPage:
                module.process_calls.append(
                    ("terminal_tail", {"process_id": self._ref.id, "lines": lines})
                )
                return _FakeTerminalPage(
                    lines=["hi"],
                    before=_FakeTerminalCursor("t0"),
                    after=_FakeTerminalCursor("t1"),
                    at_head=True,
                    at_tail=True,
                )

        class _FakeProcessHandle:
            def __init__(self, ref: _FakeProcessRef) -> None:
                self.ref = ref
                self.output = _FakeOutput(ref)
                self.terminal = _FakeTerminal(ref)

            def _assert_expected_pty(self) -> None:
                expected = getattr(module, "expected_pty_by_pid", {}).get(self.ref.id)
                if expected is not None and self.ref.pty != expected:
                    raise _FakeInvalidArgumentError(
                        f"ProcessRef.pty mismatch for {self.ref.id}: "
                        f"got {self.ref.pty!r}, expected {expected!r}"
                    )

            async def inspect(self) -> _FakeProcessInfo:
                module.process_calls.append(
                    ("inspect", {"process_id": self.ref.id, "pty": self.ref.pty})
                )
                if module.proc_inspect_hook is not None:
                    res = module.proc_inspect_hook(self.ref.id)
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, _FakeProcessInfo):
                        return res
                state = getattr(module, "inspect_state_by_pid", {}).get(self.ref.id, "running")
                outcome = (
                    _FakeProcessOutcome(exit=_FakeExitStatus(code=0, signal=None))
                    if state == "completed"
                    else None
                )
                return _FakeProcessInfo(
                    process=self.ref,
                    state=state,
                    native_state=state,
                    outcome=outcome,
                )

            async def wait(self, *, timeout: float | None = None) -> _FakeProcessOutcome:  # noqa: ASYNC109
                module.process_calls.append(
                    ("wait", {"process_id": self.ref.id, "timeout": timeout, "pty": self.ref.pty})
                )
                if module.proc_wait_hook is not None:
                    res = module.proc_wait_hook(self.ref.id)
                    if asyncio.iscoroutine(res):
                        res = await res
                if module.wait_error is not None:
                    raise module.wait_error
                return _FakeProcessOutcome(exit=_FakeExitStatus(code=0, signal=None))

            async def send_input(self, data: bytes) -> None:
                assert isinstance(data, bytes)
                self._assert_expected_pty()
                module.process_calls.append(
                    ("send_input", {"process_id": self.ref.id, "data": data, "pty": self.ref.pty})
                )

            async def close_stdin(self) -> None:
                self._assert_expected_pty()
                if self.ref.pty is True:
                    raise _FakeUnsupportedError("PTY process does not support close_stdin")
                module.process_calls.append(
                    ("close_stdin", {"process_id": self.ref.id, "pty": self.ref.pty})
                )

            async def signal(self, sig: int) -> None:
                module.process_calls.append(("signal", {"process_id": self.ref.id, "signal": sig}))
                if module.signal_error is not None:
                    raise module.signal_error

            async def kill(self) -> None:
                module.process_calls.append(("kill", {"process_id": self.ref.id}))
                if module.proc_kill_hook is not None:
                    res = module.proc_kill_hook(self.ref.id)
                    if asyncio.iscoroutine(res):
                        await res

        class AsyncProcessManager:
            def __init__(
                self,
                backend: AsyncBackend,
                *,
                target: _FakeSandboxRef | None = None,
                connection: AsyncConnection | None = None,
            ) -> None:
                self._backend = backend
                self.backend = backend.backend
                self._target = target
                self._connection = connection

            async def spawn(
                self,
                argv: Sequence[str],
                *,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                stdin: bool = False,
                pty: tuple[int, int] | None = None,
            ) -> _FakeProcessHandle:
                if pty is not None:
                    assert isinstance(pty, tuple) and len(pty) == 2
                    assert all(isinstance(v, int) and not isinstance(v, bool) for v in pty)
                module.process_calls.append(
                    (
                        "spawn",
                        {"argv": list(argv), "cwd": cwd, "env": env, "stdin": stdin, "pty": pty},
                    )
                )
                spawned_count = getattr(module, "_spawn_seq", 0) + 1
                module._spawn_seq = spawned_count
                if module.next_spawn_pid is not None:
                    pid = module.next_spawn_pid
                    module.next_spawn_pid = None
                else:
                    pid = "proc_1" if spawned_count == 1 else f"proc_{spawned_count}"
                is_pty = pty is not None
                if not hasattr(module, "expected_pty_by_pid"):
                    module.expected_pty_by_pid = {}
                module.expected_pty_by_pid[pid] = is_pty
                return _FakeProcessHandle(_FakeProcessRef(self.backend, pid, pty=is_pty))

            async def list(self) -> list[_FakeProcessInfo]:
                module.process_calls.append(("list", {}))
                list_hook = getattr(module, "pm_list_hook", None)
                if list_hook is not None:
                    return await list_hook()
                pty_map: dict[str, bool] = getattr(module, "expected_pty_by_pid", {})
                state_map: dict[str, str] = getattr(module, "inspect_state_by_pid", {})
                if pty_map:
                    return [
                        _FakeProcessInfo(
                            process=_FakeProcessRef(self.backend, pid, pty=is_pty),
                            state=state_map.get(pid, "running"),
                            native_state=state_map.get(pid, "running"),
                            outcome=(
                                _FakeProcessOutcome(exit=_FakeExitStatus(code=0, signal=None))
                                if state_map.get(pid, "running") == "completed"
                                else None
                            ),
                        )
                        for pid, is_pty in pty_map.items()
                    ]
                return [
                    _FakeProcessInfo(
                        process=_FakeProcessRef(self.backend, "proc_1", pty=True),
                        state="running",
                        native_state="running",
                        outcome=None,
                    )
                ]

            def get(self, ref: _FakeProcessRef) -> _FakeProcessHandle:
                assert isinstance(ref, _FakeProcessRef), f"Expected ProcessRef, got {type(ref)}"
                return _FakeProcessHandle(ref)

        self.BackendConfig = BackendConfig
        self.SandboxSpec = SandboxSpec
        self.AsyncBackend = AsyncBackend
        self.AsyncSandboxManager = AsyncSandboxManager
        self.AsyncConnection = AsyncConnection
        self.AsyncProcessManager = AsyncProcessManager

    def list_backends(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.descriptors.values()]


def _process_manager_caps() -> dict[str, Any]:
    return {
        "probe": True,
        "list": True,
        "spawn_modes": [{"pty": False, "stdin": True}, {"pty": True, "stdin": True}],
        "process": {
            "pause": False,
            "start": False,
            "restart": False,
            "kill": "request_termination",
            "remove": False,
            "input": {
                "constraints": {"content": "bytes", "max_bytes": 65536},
                "close": True,
            },
            "resize": True,
            "supported_signals": [2, 9, 15],
            "detached": True,
            "reconnect": True,
            "daemon_restart_recovery": False,
            "completion": "os_exit",
        },
        "output": {
            "read": True,
            "tail": True,
            "read_channels": ["stdout", "stderr", "combined"],
            "subscribe": {"initial": None, "reconnect": None},
        },
        "terminal": {"read": False, "tail": True, "screen": True},
    }


def _sample_descriptors() -> dict[str, dict[str, Any]]:
    """BackendDescriptors strictly conforming to ``opensol.capabilities.BackendDescriptor``."""
    return {
        "e2b": {
            "backend": "e2b",
            "capabilities": {
                "sandboxes": "forbidden",
                "connection": "required",
                "processes": "required",
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": {
                "list": True,
                "create": True,
                "sandbox": {
                    "inspect": True,
                    "start": True,
                    "stop": {"preserves_memory": True},
                    "delete": True,
                    "fork": {"preserves_memory": True, "supports_immutable_point": False},
                    "set_timeout": True,
                    "port_exposure": True,
                },
            },
            "connection": {
                "stdin": {"content": "bytes", "max_bytes": None},
                "timeout": True,
                "separate_stderr": True,
                "cancellation": "request_target_termination",
                "transfer": {"file": True, "archive": False},
            },
            "process_manager": _process_manager_caps(),
        },
        "custom_cloud_vm": {
            "backend": "custom_cloud_vm",
            "capabilities": {
                "sandboxes": "forbidden",
                "connection": "required",
                "processes": "required",
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": {
                "list": True,
                "create": True,
                "sandbox": {
                    "inspect": True,
                    "start": True,
                    "stop": {"preserves_memory": False},
                    "delete": True,
                    "fork": {"preserves_memory": False, "supports_immutable_point": True},
                    "set_timeout": False,
                    "port_exposure": True,
                },
            },
            "connection": {
                "stdin": {"content": "bytes", "max_bytes": None},
                "timeout": True,
                "separate_stderr": True,
                "cancellation": "request_target_termination",
                "transfer": {"file": True, "archive": True},
            },
            "process_manager": _process_manager_caps(),
        },
        "archive_box": {
            "backend": "archive_box",
            "capabilities": {
                "sandboxes": "forbidden",
                "connection": "required",
                "processes": None,
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": {
                "list": True,
                "create": True,
                "sandbox": {
                    "inspect": True,
                    "start": True,
                    "stop": {"preserves_memory": False},
                    "delete": True,
                    "fork": None,
                    "set_timeout": False,
                    "port_exposure": True,
                },
            },
            "connection": {
                "stdin": {"content": "bytes", "max_bytes": None},
                "timeout": True,
                "separate_stderr": True,
                "cancellation": "request_target_termination",
                "transfer": {"file": True, "archive": True},
            },
            "process_manager": None,
        },
        "mem_snap_vm": {
            "backend": "mem_snap_vm",
            "capabilities": {
                "sandboxes": "forbidden",
                "connection": "required",
                "processes": None,
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": {
                "list": True,
                "create": True,
                "sandbox": {
                    "inspect": True,
                    "start": True,
                    "stop": {"preserves_memory": True},
                    "delete": True,
                    "fork": {"preserves_memory": True, "supports_immutable_point": True},
                    "set_timeout": True,
                    "port_exposure": True,
                },
            },
            "connection": {
                "stdin": {"content": "bytes", "max_bytes": None},
                "timeout": True,
                "separate_stderr": True,
                "cancellation": "request_target_termination",
                "transfer": {"file": True, "archive": True},
            },
            "process_manager": None,
        },
        "ssh": {
            "backend": "ssh",
            "capabilities": {
                "sandboxes": None,
                "connection": "forbidden",
                "processes": None,
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": None,
            "connection": {
                "stdin": {"content": "bytes", "max_bytes": None},
                "timeout": True,
                "separate_stderr": True,
                "cancellation": "request_target_termination",
                "transfer": {"file": True, "archive": True},
            },
            "process_manager": None,
        },
        "no_fork_box": {
            "backend": "no_fork_box",
            "capabilities": {
                "sandboxes": "forbidden",
                "connection": "required",
                "processes": None,
                "connection_dependency": "forbidden",
            },
            "sandbox_manager": {
                "list": True,
                "create": True,
                "sandbox": {
                    "inspect": True,
                    "start": True,
                    "stop": {"preserves_memory": False},
                    "delete": True,
                    "fork": None,
                    "set_timeout": False,
                    "port_exposure": False,
                },
            },
            "connection": {
                "stdin": None,
                "timeout": False,
                "separate_stderr": False,
                "cancellation": "no_target_termination_guarantee",
                "transfer": {"file": False, "archive": False},
            },
            "process_manager": None,
        },
    }


def _make_daemon_http_client(
    daemon_busy: dict[str, int],
    reset_calls: list[dict[str, Any]],
    *,
    caps_payload: dict[str, Any] | None = None,
) -> httpx.AsyncClient:
    """In-process mock Go kaly-machine daemon matching exact Go wire keys."""
    effective_caps = caps_payload or {
        "tunnel": {"enabled": True},
        "files": {"enabled": True, "mode": "rw"},
        "oar": {"enabled": True},
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/state":
            return httpx.Response(200, json=dict(daemon_busy))
        if request.url.path == "/v1/reset-ephemeral":
            body = json.loads(request.content.decode("utf-8"))
            reset_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "tunnels_cleared": daemon_busy.get("active_tunnels", 0),
                    "oar_sessions_terminated": daemon_busy.get("active_oar_sessions", 0),
                    "oar_session_dirs_purged": bool(body.get("purge_oar_session_dirs")),
                },
            )
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json=effective_caps)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


# ---------------------------------------------------------------------------
# 1. Models, Orthogonal Profile, Credential Safety & Real OpenSOL Discovery
# ---------------------------------------------------------------------------


def test_machine_handle_ref_roundtrip_and_credential_safety() -> None:
    caps = MachineCapabilities(
        ownership_mode="managed",
        sleep_behavior="hibernate_on_idle",
        supports_keep_awake=True,
        fork_fidelity="memory_and_fs",
        opensol_raw={"sandbox_manager": {"sandbox": {"set_timeout": True}}},
    )
    handle = MachineHandle(
        machine_id="m_01",
        backend_type="e2b",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="managed",
        profile_id="e2b-prod",
        sandbox_id="sbx_abc123",
        capabilities=caps,
    )
    raw = handle.to_machine_ref()
    parsed = json.loads(raw)
    assert parsed["v"] == 1
    assert parsed["ownership_mode"] == "managed"
    assert parsed["profile_id"] == "e2b-prod"
    assert parsed["sandbox_ref"] == {"backend": "e2b", "id": "sbx_abc123"}
    assert parsed["capabilities"]["sleep_behavior"] == "hibernate_on_idle"

    restored = MachineHandle.from_machine_ref(
        raw,
        machine_id="m_01",
        backend_type="e2b",
        namespace="ns1",
        resource_group_id="rg1",
    )
    assert restored.sandbox_id == "sbx_abc123"
    assert restored.ownership_mode == "managed"
    assert restored.capabilities is not None
    assert restored.capabilities.fork_fidelity == "memory_and_fs"

    # Backend mismatch fails closed.
    with pytest.raises(MachineConfigError):
        MachineHandle.from_machine_ref(
            raw,
            machine_id="m_01",
            backend_type="docker",
            namespace="ns1",
            resource_group_id="rg1",
        )

    # Sensitive keys cannot be smuggled into local_layout.
    bad_handle = MachineHandle(
        machine_id="m_02",
        backend_type="local",
        namespace="ns1",
        resource_group_id="rg1",
        local_layout={"api_key": "sk-secret"},
    )
    with pytest.raises(MachineConfigError):
        bad_handle.to_machine_ref()

    # MachineBackendProfile & DaemonDialConfig reject legacy keys and redact secrets from repr().
    assert not hasattr(DaemonDialConfig(), "oar_landlock")
    with pytest.raises(MachineConfigError, match="oar_landlock"):
        DaemonDialConfig.from_dict({"mode": "local_uds", "oar_landlock": True})
    with pytest.raises(MachineConfigError, match="transport_dial_mode"):
        MachineBackendProfile.from_dict(
            {"backend": "docker", "transport_dial_mode": "docker_net"}
        )

    prof = MachineBackendProfile(
        profile_id="p1",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "super-secret-e2b-key"},
        daemon_dial=DaemonDialConfig(mode="opensol_expose", control_token="super-secret-ctrl"),
    )
    rendered = repr(prof)
    assert "super-secret-e2b-key" not in rendered
    assert "super-secret-ctrl" not in rendered


def test_control_endpoint_ws_url_derivation() -> None:
    ep_http = ControlEndpoint(
        control_url="http://127.0.0.1:8780/",
        control_token="secret",
        dial_mode="local_uds",
    )
    assert ep_http.tunnel_stream_ws_url("tun123") == "ws://127.0.0.1:8780/v1/tunnels/tun123/stream"
    assert "secret" not in repr(ep_http)

    ep_https = ControlEndpoint(
        control_url="https://8780-sbx1.e2b.app/base",
        control_token="secret",
        dial_mode="opensol_expose",
    )
    assert (
        ep_https.tunnel_stream_ws_url("tun999")
        == "wss://8780-sbx1.e2b.app/base/v1/tunnels/tun999/stream"
    )
    with pytest.raises(MachineConfigError):
        ep_http.tunnel_stream_ws_url("bad/id")


def test_real_opensol_list_backends_and_capability_projection() -> None:
    """Verify real compiled opensol wheel drives registry & projection with zero static tables."""
    assert project_sleep_behavior(None) == "never"
    assert project_sleep_behavior({"preserves_memory": True}) == "hibernate_on_idle"
    assert project_sleep_behavior({"preserves_memory": False}) == "ephemeral"

    backends = real_opensol.list_backends()
    names = {b["backend"] for b in backends}
    assert {"local", "docker", "e2b", "ssh", "openshell", "agent-sandbox"}.issubset(names)

    reg = create_default_registry(daemon_binary="/opt/bin/td")
    for name in ("local", "docker", "e2b", "ssh", "openshell", "agent-sandbox"):
        assert name in reg

    caps_map = reg.list_capabilities()
    assert caps_map["local"].sleep_behavior == "never"
    assert caps_map["local"].supports_keep_awake is False
    assert caps_map["e2b"].sleep_behavior == "hibernate_on_idle"
    assert caps_map["e2b"].supports_native_set_timeout is True
    assert caps_map["docker"].sleep_behavior == "ephemeral"
    assert caps_map["docker"].supports_native_set_timeout is False
    assert caps_map["ssh"].sleep_behavior == "never"
    assert caps_map["e2b"].opensol_raw["backend_name"] == "e2b"

    # opensol_expose MUST fail closed on daemon.enabled when backend lacks port_exposure.
    no_port_caps = project_machine_capabilities(
        {
            "backend_name": "no_port",
            "sandbox_manager": {"sandbox": {"port_exposure": False}},
            "connection": {"transfer": {"file": True, "archive": False}},
        },
        profile=MachineBackendProfile(
            profile_id="no_port_p",
            backend="no_port",
            ownership_mode="managed",
            daemon_dial=DaemonDialConfig(mode="opensol_expose"),
        ),
        ownership_mode="managed",
    )
    assert no_port_caps.daemon.enabled is False
    assert no_port_caps.files.via == "opensol_transfer"

    with pytest.raises(MachineConfigError):
        reg.get("totally_unknown_backend")

    empty_reg = MachineBackendRegistry()
    assert empty_reg.registered_types() == ()
    assert "local" not in empty_reg


def _is_dir(path_str: str) -> bool:
    return Path(path_str).is_dir()


@pytest.mark.asyncio
async def test_real_opensol_local_backend_lifecycle_and_truncation(tmp_path: Path) -> None:
    """Drive the real Rust LocalBackend through OpenSolMachineRuntime (zero fallback code)."""
    profile = MachineBackendProfile(
        profile_id="local-real",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="mc_real_local",
            namespace="ns_local",
            resource_group_id="rg_local",
            backend_type="local",
        )
    )
    try:
        assert handle.ownership_mode == "managed"
        assert handle.local_layout is not None
        assert _is_dir(handle.local_layout["workspace_dir"])

        info = await backend.inspect(handle)
        assert info.state == "running"

        res = await backend.exec(handle, ["sh", "-c", "printf 'hello-opensol'"])
        assert res.exit_code == 0
        assert res.stdout == b"hello-opensol"
        assert res.truncated is False

        trunc = await backend.exec(
            handle,
            ["sh", "-c", "python3 -c \"import sys; sys.stdout.write('A' * 4096)\""],
            max_output_bytes=128,
        )
        assert trunc.exit_code == 0
        assert trunc.truncated is True
        assert len(trunc.stdout) <= 128
    finally:
        await backend.destroy(handle)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary unavailable")
async def test_real_opensol_compiled_layer3_tmux_process_operations(tmp_path: Path) -> None:
    """Run Layer-3 process_operation through the REAL compiled opensol wheel (local + tmux)."""
    import tempfile

    async def _run_tmux(*args: str, check: bool = True) -> None:
        proc = await asyncio.create_subprocess_exec(
            "tmux",
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await proc.wait()
        if check and rc != 0:
            raise RuntimeError(f"tmux {args} failed with rc={rc}")

    # Keep socket_path short (<104 bytes) to satisfy Linux sockaddr_un.sun_path limit for tmux -S.
    short_dir = Path(tempfile.mkdtemp(prefix="kt_"))
    tmux_sock = short_dir / "t.sock"
    # OpenSOL tmux adapter connects to a caller-owned running tmux server (never starts its own).
    await _run_tmux("-S", str(tmux_sock), "-f", "/dev/null", "new-session", "-d", "-s", "_srv")
    await _run_tmux("-S", str(tmux_sock), "set-option", "-s", "exit-empty", "off")
    profile = MachineBackendProfile(
        profile_id="local-tmux-real",
        backend="local",
        ownership_mode="managed",
        opensol_process_manager_config={
            "backend": "tmux",
            "config": {"socket_path": str(tmux_sock), "session_prefix": "kalyl3_"},
        },
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    handle = await runtime.create(
        MachineCreateSpec(
            machine_id="mc_real_tmux",
            namespace="ns_l3",
            resource_group_id="rg_l3",
            backend_type="local",
        )
    )
    proc_id: str | None = None
    try:
        assert handle.capabilities is not None
        assert handle.capabilities.processes["enabled"] is True

        spawned = await runtime.process_operation(
            handle,
            action="spawn",
            params={
                "cmd": ["sh", "-c", "echo REAL_TMUX_BOOT; seq 1 35; cat"],
                "pty": {"cols": 80, "rows": 24},
                "stdin": True,
            },
        )
        proc_id = spawned["process_id"]
        assert proc_id
        assert spawned["pty"] is True

        listed = await runtime.process_operation(handle, action="list")
        assert any(p["id"] == proc_id for p in listed["processes"])

        inspected = await runtime.process_operation(
            handle, action="inspect", params={"process_id": proc_id, "pty": True}
        )
        assert inspected["process_id"] == proc_id
        assert inspected["state"] in ("running", "completed")

        sent = await runtime.process_operation(
            handle,
            action="input",
            params={"process_id": proc_id, "pty": True, "data": "echo REAL_PING_OK\n"},
        )
        assert sent["written"] == len(b"echo REAL_PING_OK\n")

        # Wait briefly for tmux pane to echo input & render screen + scrollback tail.
        screen_text = ""
        for _ in range(20):
            scr = await runtime.process_operation(
                handle, action="terminal_screen", params={"process_id": proc_id, "pty": True}
            )
            screen_text = scr["screen"]
            if "REAL_PING_OK" in screen_text:
                break
            await asyncio.sleep(0.05)
        assert "REAL_PING_OK" in screen_text

        tail = await runtime.process_operation(
            handle,
            action="terminal_tail",
            params={"process_id": proc_id, "pty": True, "lines": 50},
        )
        assert "REAL_TMUX_BOOT" in tail["tail"] or "REAL_PING_OK" in tail["tail"]

        killed = await runtime.process_operation(
            handle, action="kill", params={"process_id": proc_id, "pty": True}
        )
        assert killed["killed"] is True
        proc_id = None
    finally:
        if proc_id is not None:
            try:
                await runtime.process_operation(
                    handle, action="kill", params={"process_id": proc_id, "pty": True}
                )
            except Exception:
                pass
        await runtime.destroy(handle)
        await runtime.aclose()
        await _run_tmux("-S", str(tmux_sock), "kill-server", check=False)
        shutil.rmtree(short_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 2. Pooled AsyncBackend, Eviction, Rotation, Stopped-on-Create & Lease Keepalive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pooled_backend_eviction_rotation_and_stopped_on_create() -> None:
    """Verify pooling, full profile/pool eviction (P0-2), stopped-on-create start() (P1-1), & O2."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    fake.initial_state_by_backend["e2b"] = "stopped"
    daemon_busy = {"active_tunnels": 0, "active_oar_sessions": 0}
    reset_calls: list[dict[str, Any]] = []
    http_client = _make_daemon_http_client(daemon_busy, reset_calls)

    prof_v1 = MachineBackendProfile(
        profile_id="e2b-pool",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "key-v1"},
        daemon_dial=DaemonDialConfig(mode="opensol_expose", port=8780, control_token="tok"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"e2b": prof_v1},
        opensol_module=fake,
        http_client=http_client,
        default_lease_keepalive_interval=0.02,
    )
    try:
        # P1-1: stopped-on-create sandbox MUST call start() before returning running!
        h1 = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_e2b_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        assert h1.sandbox_id is not None
        assert h1.sandbox_id in fake.start_calls
        assert fake.sandboxes[("e2b", h1.sandbox_id)]["state"] == "running"

        h2 = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_e2b_2",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        assert len(fake.backend_creations) == 1

        # Native fork on stopped-on-create backend MUST also start the forked child!
        fork_res = await runtime.fork_machine(
            h1,
            target_machine_id="mc_e2b_fork_start",
            target_namespace="ns1",
            target_resource_group_id="rg1",
            fidelity="memory_and_fs",
        )
        assert fork_res.handle.sandbox_id is not None
        assert fork_res.handle.sandbox_id in fake.start_calls
        assert fake.sandboxes[("e2b", fork_res.handle.sandbox_id)]["state"] == "running"

        # O2 expose_port + live /v1/capabilities introspection.
        ep = await runtime.get_control_endpoint(h1)
        assert ep.dial_mode == "opensol_expose"
        assert ep.control_url == f"https://8780-{h1.sandbox_id}.sandbox.test"
        assert ep.extra_headers["X-Sandbox-Route"] == h1.sandbox_id
        assert (h1.sandbox_id, 8780) in fake.expose_port_calls

        # P2-1(a): Per-machine rebind of h2 onto key-v2 (same profile_id) preserves active
        # sibling h1's key-v1 pool entry alongside h2's key-v2 entry (pool_size == 2)!
        prof_v2 = MachineBackendProfile(
            profile_id="e2b-pool",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-v2"},
            daemon_dial=DaemonDialConfig(mode="opensol_expose", port=8780, control_token="tok2"),
        )
        runtime.bind_machine_profile(h2.machine_id, prof_v2)
        await runtime.inspect(h2)
        assert len(fake.backend_creations) == 2
        assert runtime.pool_size == 2

        # P0-2 & P3-2: evict_credentials purges pool AND behavioral post-eviction check proves
        # revoked key-v2 is no longer reused on subsequent backend construction.
        evicted = runtime.evict_credentials(profile_id="e2b-pool")
        assert evicted == 2
        assert runtime.pool_size == 0
        # Because e2b-pool was boot-registered in profiles={}, runtime keeps the boot profile
        # template but rebuilds a fresh AsyncBackend instead of reusing the evicted handle.
        creations_before = len(fake.backend_creations)
        await runtime.inspect(h1)
        assert len(fake.backend_creations) == creations_before + 1
        assert fake.backend_creations[-1][1].get("api_key") == "key-v1"
    finally:
        await runtime.aclose()
        await http_client.aclose()


@pytest.mark.asyncio
async def test_lease_keepalive_o5_expires_at_non_shortening_and_ephemeral_heartbeat() -> None:
    """Verify O5 expires_at early refresh, keep_awake non-shortening, and ephemeral lease guard."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    heartbeats: list[str] = []

    async def _on_hb(machine_id: str) -> None:
        heartbeats.append(machine_id)

    e2b_prof = MachineBackendProfile(
        profile_id="e2b-ka",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    vm_prof = MachineBackendProfile(
        profile_id="vm-eph",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"e2b": e2b_prof, "custom_cloud_vm": vm_prof},
        opensol_module=fake,
        default_lease_keepalive_interval=0.02,
        on_lease_heartbeat=_on_hb,
    )
    try:
        h_e2b = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_ka_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        assert h_e2b.sandbox_id is not None

        # Case A: Long existing keep_awake window (expires in 1800s) MUST NOT be shortened to 300s!
        fake.sandboxes[("e2b", h_e2b.sandbox_id)]["expires_at"] = (
            datetime.now(UTC) + timedelta(seconds=1800)
        ).isoformat()
        fake.set_timeout_calls.clear()
        async with await runtime.acquire(
            h_e2b,
            enable_keepalive=True,
            keepalive_interval_seconds=0.02,
        ):
            await asyncio.sleep(0.06)
        assert fake.set_timeout_calls == [], "Must not shorten a longer active expires_at window"

        # Case B: Imminent O5 expires_at (expires in 30s) triggers immediate early refresh!
        fake.sandboxes[("e2b", h_e2b.sandbox_id)]["expires_at"] = (
            datetime.now(UTC) + timedelta(seconds=30)
        ).isoformat()
        async with await runtime.acquire(
            h_e2b,
            enable_keepalive=True,
            keepalive_interval_seconds=5.0,
        ):
            await asyncio.sleep(0.08)
        assert any(
            sid == h_e2b.sandbox_id and ttl >= 300.0 for sid, ttl in fake.set_timeout_calls
        )
        assert fake.stop_calls == []

        # Case C: Ephemeral backend without native set_timeout refreshes heartbeat & blocks stop.
        h_vm = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_eph_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        async with await runtime.acquire(
            h_vm, enable_keepalive=True, keepalive_interval_seconds=0.02
        ):
            assert runtime.has_active_lease(h_vm.machine_id) is True
            assert await runtime.stop_idle(h_vm) is False
            assert fake.stop_calls == []
            await asyncio.sleep(0.06)
        assert runtime.has_active_lease(h_vm.machine_id) is False
        assert "mc_eph_1" in heartbeats
        assert await runtime.stop_idle(h_vm) is True
        assert h_vm.sandbox_id in fake.stop_calls
    finally:
        await runtime.aclose()


# ---------------------------------------------------------------------------
# 3. Managed vs Attached Ownership & Honest Error Mapping (P1-9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attached_vs_managed_ownership_and_honest_error_mapping() -> None:
    fake = _FakeOpenSolModule(_sample_descriptors())
    ssh_prof = MachineBackendProfile(
        profile_id="ssh-devbox",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "dev@box.internal"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    e2b_attached_prof = MachineBackendProfile(
        profile_id="e2b-existing",
        backend="e2b",
        ownership_mode="attached",
        opensol_config={"api_key": "k"},
        default_sandbox_spec={"sandbox_id": "preexisting_sbx"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    fake.sandboxes[("e2b", "preexisting_sbx")] = {"state": "running"}

    runtime = OpenSolMachineRuntime(
        profiles={"ssh": ssh_prof, "e2b": e2b_attached_prof},
        opensol_module=fake,
    )
    try:
        h_ssh = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_ssh_1",
                namespace="ns",
                resource_group_id="rg",
                backend_type="ssh",
                ownership_mode="attached",
            )
        )
        assert h_ssh.ownership_mode == "attached"
        assert h_ssh.capabilities is not None
        assert h_ssh.capabilities.sleep_behavior == "never"
        assert h_ssh.capabilities.supports_keep_awake is False
        assert h_ssh.capabilities.files.via == "opensol_transfer"
        assert h_ssh.capabilities.files.supports_list is False

        h_att = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_e2b_att",
                namespace="ns",
                resource_group_id="rg",
                backend_type="e2b",
                ownership_mode="attached",
            )
        )
        assert h_att.sandbox_id == "preexisting_sbx"
        await runtime.detach(h_att)
        assert fake.destroy_calls == []
        assert ("e2b", "preexisting_sbx") in fake.sandboxes

        await runtime.destroy(h_att)
        assert fake.destroy_calls == []
        assert ("e2b", "preexisting_sbx") in fake.sandboxes

        # P1-9: signal-killed exec (exit_code=None, signal=9) returns -9 without TypeError!
        h_mgr_live = MachineHandle(
            machine_id="mc_e2b_live",
            backend_type="e2b",
            namespace="ns",
            resource_group_id="rg",
            ownership_mode="managed",
            profile_id="e2b-existing",
            sandbox_id="preexisting_sbx",
        )
        fake.exec_handler = lambda _kw: _FakeExecResult(
            stdout=b"", stderr=b"killed", exit_code=None, signal=9
        )
        sig_res = await runtime.exec(h_mgr_live, ["sleep", "999"])
        assert sig_res.exit_code == -9

        # P1-9: Non-sandbox NotFoundError on live sandbox MUST NOT raise 410 MachineLostError!
        def _missing_bin(_kw: dict[str, Any]) -> _FakeExecResult:
            raise _FakeNotFoundError("executable not found")

        fake.exec_handler = _missing_bin
        with pytest.raises(MachineConfigError) as exc_live:
            await runtime.exec(h_mgr_live, ["no_such_binary"])
        assert not isinstance(exc_live.value, MachineLostError)

        # Missing file on live sandbox raises FileNotFoundError (maps to 404, never 410).
        with pytest.raises(FileNotFoundError):
            await runtime.transfer_read_file(h_mgr_live, "missing.txt")

        # When sandbox disappears: attached -> MachineUnavailableError; managed -> MachineLostError.
        fake.exec_handler = None
        fake.sandboxes.pop(("e2b", "preexisting_sbx"))
        with pytest.raises(MachineUnavailableError) as att_gone:
            await runtime.inspect(h_att)
        assert not isinstance(att_gone.value, MachineLostError)

        with pytest.raises(MachineLostError):
            await runtime.inspect(h_mgr_live)
    finally:
        await runtime.aclose()


# ---------------------------------------------------------------------------
# 4. Unified Fork / Snapshot Fidelity, 409 Busy Gate, Reset-Ephemeral, O4 Transfer & Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fork_snapshot_fidelity_busy_gate_reset_ephemeral_and_o4_transfer(
    tmp_path: Path,
) -> None:
    fake = _FakeOpenSolModule(_sample_descriptors())
    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    snap_backend = PortableSnapshotBackend(store)

    daemon_busy = {"active_tunnels": 0, "active_oar_sessions": 0}
    reset_calls: list[dict[str, Any]] = []
    http_client = _make_daemon_http_client(daemon_busy, reset_calls)

    vm_prof = MachineBackendProfile(
        profile_id="vm-prof",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template="http://vm.local:8780",
            control_token="ctrl-tok",
        ),
    )
    e2b_prof = MachineBackendProfile(
        profile_id="e2b-prof",
        backend="e2b",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="opensol_expose",
            port=8780,
            control_token="e2b-ctrl-tok",
        ),
    )
    archive_prof = MachineBackendProfile(
        profile_id="archive-prof",
        backend="archive_box",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    archive_ro_prof = MachineBackendProfile(
        profile_id="archive-ro-prof",
        backend="archive_box",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none", files_mode="ro"),
    )
    mem_snap_prof = MachineBackendProfile(
        profile_id="mem-snap-prof",
        backend="mem_snap_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="opensol_expose",
            port=8780,
            control_token="ms-ctrl-tok",
        ),
    )
    nofork_prof = MachineBackendProfile(
        profile_id="nofork-prof",
        backend="no_fork_box",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={
            "custom_cloud_vm": vm_prof,
            "e2b": e2b_prof,
            "archive_box": archive_prof,
            "mem_snap_vm": mem_snap_prof,
            "no_fork_box": nofork_prof,
        },
        opensol_module=fake,
        snapshot_backend=snap_backend,
        artifact_store=store,
        http_client=http_client,
    )

    try:
        # 1. Generic non-hardcoded backend ("custom_cloud_vm") works without ANY vendor branch!
        h_vm = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_vm_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        assert h_vm.sandbox_id is not None
        assert h_vm.capabilities is not None
        assert h_vm.capabilities.fork_fidelity == "filesystem_only"
        assert h_vm.capabilities.processes["enabled"] is True

        # Requesting memory_and_fs on filesystem_only backend -> fail closed 400!
        with pytest.raises(MachineUnsupportedError):
            await runtime.fork_machine(
                h_vm,
                target_machine_id="mc_vm_bad_fid",
                target_namespace="ns1",
                target_resource_group_id="rg1",
                fidelity="memory_and_fs",
            )

        # Native filesystem_only fork calls reset-ephemeral on child (P2-1).
        reset_before = len(reset_calls)
        fork_res = await runtime.fork_machine(
            h_vm,
            target_machine_id="mc_vm_fork",
            target_namespace="ns1",
            target_resource_group_id="rg1",
            fidelity="auto",
        )
        assert fork_res.actual_fidelity == "filesystem_only"
        assert fork_res.handle.machine_id == "mc_vm_fork"
        assert len(reset_calls) == reset_before + 1

        # 2. memory_and_fs fork (e2b): GET /v1/state -> 409 MachineBusyError when busy,
        #    and POST /v1/reset-ephemeral on forked child when idle!
        h_e2b = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_e2b_o4",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        daemon_busy["active_oar_sessions"] = 1
        with pytest.raises(MachineBusyError):
            await runtime.fork_machine(
                h_e2b,
                target_machine_id="mc_e2b_busy",
                target_namespace="ns1",
                target_resource_group_id="rg1",
                fidelity="memory_and_fs",
            )
        daemon_busy["active_oar_sessions"] = 0

        reset_before = len(reset_calls)
        e2b_fork = await runtime.fork_machine(
            h_e2b,
            target_machine_id="mc_e2b_fork",
            target_namespace="ns1",
            target_resource_group_id="rg1",
            fidelity="memory_and_fs",
        )
        assert e2b_fork.actual_fidelity == "memory_and_fs"
        assert len(reset_calls) == reset_before + 1
        assert reset_calls[-1]["purge_oar_session_dirs"] is True

        # 3. P1-10: No speculative sandbox.create_snapshot() probe exists in OpenSOL.
        #    Explicit memory_and_fs snapshot fails closed (never mislabels a tar archive as
        #    memory_and_fs), while fidelity="auto" honestly downgrades to filesystem_only
        #    backed by artifact://, and non-artifact:// or cross-backend restores fail closed!
        h_ms = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_ms_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="mem_snap_vm",
            )
        )
        with pytest.raises(MachineUnsupportedError):
            await runtime.create_snapshot(h_ms, fidelity="memory_and_fs")

        downgraded_snap = await runtime.create_snapshot(h_ms, fidelity="auto", label="fs-pt")
        assert downgraded_snap.actual_fidelity == "filesystem_only"
        assert downgraded_snap.snapshot_ref.startswith("artifact://")

        # Non-artifact:// snapshot_ref fails closed rather than provisioning a blank sandbox!
        with pytest.raises(MachineUnsupportedError, match="non-artifact"):
            await runtime.create(
                MachineCreateSpec(
                    machine_id="mc_ms_bad_ref",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="mem_snap_vm",
                    source=MachineSourceFromSnapshot(kind="snapshot", snapshot_id="snap_native"),
                    resolved_snapshot_ref="native://mem_snap_vm/sbx/pt1",
                    resolved_snapshot_fidelity="memory_and_fs",
                    resolved_snapshot_backend="mem_snap_vm",
                )
            )

        # Cross-backend snapshot restore fails closed upfront!
        with pytest.raises(MachineUnsupportedError, match="backend"):
            await runtime.create(
                MachineCreateSpec(
                    machine_id="mc_ms_xbackend",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="e2b",
                    source=MachineSourceFromSnapshot(kind="snapshot", snapshot_id="snap_ms_1"),
                    resolved_snapshot_ref=downgraded_snap.snapshot_ref,
                    resolved_snapshot_fidelity="filesystem_only",
                    resolved_snapshot_backend="mem_snap_vm",
                )
            )

        # 4. O4 file transfer + ro enforcement + 413 cap + Content-Disposition escaping!
        h_arch = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_arch_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="archive_box",
            )
        )
        wr = await runtime.transfer_write_file(h_arch, "app/main.py", b"print('hi')")
        assert wr["bytes_written"] == len(b"print('hi')")
        rd = await runtime.transfer_read_file(h_arch, "app/main.py")
        assert rd["content"] == "print('hi')"

        # Download returns bytes + sanitized Content-Disposition filename (no quotes/CRLF).
        dl_res = await runtime.transfer_download_file(h_arch, "app/main.py")
        assert dl_res["content"] == b"print('hi')"
        assert dl_res["content_disposition"] == 'attachment; filename="main.py"'

        await runtime.transfer_write_file(h_arch, 'bad"name\r\n.txt', b"0123456789")
        evil_res = await runtime.transfer_download_file(h_arch, 'bad"name\r\n.txt')
        assert "\r" not in evil_res["content_disposition"]
        assert "\n" not in evil_res["content_disposition"]
        assert '\\"' not in evil_res["content_disposition"]

        # P1-10: Oversize download raises 413 MachineDaemonError!
        with pytest.raises(MachineDaemonError) as cap_err:
            await runtime.transfer_download_file(h_arch, 'bad"name\r\n.txt', max_binary_bytes=4)
        assert cap_err.value.status_code == 413

        # P1-10: ro files_mode blocks transfer_write_file fail-closed!
        h_ro = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_arch_ro",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="archive_box",
                profile=archive_ro_prof,
            )
        )
        assert h_ro.capabilities is not None
        assert h_ro.capabilities.files.mode == "ro"
        with pytest.raises(PermissionError):
            await runtime.transfer_write_file(h_ro, "blocked.txt", b"nope")

        # 5. Remote Path B fork (fork=None, transfer.archive=True) + rollback on copy failure!
        path_b_fork = await runtime.fork_machine(
            h_arch,
            target_machine_id="mc_arch_fork_ok",
            target_namespace="ns1",
            target_resource_group_id="rg1",
        )
        assert path_b_fork.actual_fidelity == "filesystem_only"
        rd_forked = await runtime.transfer_read_file(path_b_fork.handle, "app/main.py")
        assert rd_forked["content"] == "print('hi')"

        # Failure during import_archive rolls back (destroys) the newly created target sandbox!
        destroys_before = len(fake.destroy_calls)
        fake.import_archive_error = _FakeTransportError("disk full on target")
        with pytest.raises(MachineUnavailableError):
            await runtime.fork_machine(
                h_arch,
                target_machine_id="mc_arch_fork_fail",
                target_namespace="ns1",
                target_resource_group_id="rg1",
            )
        fake.import_archive_error = None
        assert len(fake.destroy_calls) == destroys_before + 1

        # 6. Snapshot via O4 export_archive -> sanitized tar.zst -> restore on create!
        snap = await runtime.create_snapshot(h_arch, label="before-refactor")
        assert snap.actual_fidelity == "filesystem_only"
        assert snap.snapshot_ref.startswith("artifact://")
        raw_blob, _ = store.read_blob(namespace="ns1", artifact_uri=snap.snapshot_ref)
        with zstd.ZstdDecompressor().stream_reader(io.BytesIO(raw_blob)) as zr:
            tar_bytes = zr.read()
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            names = tf.getnames()
        assert "app/main.py" in names

        h_restored = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_arch_restored",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="archive_box",
                source=MachineSourceFromSnapshot(kind="snapshot", snapshot_id="snap_arch_1"),
                resolved_snapshot_ref=snap.snapshot_ref,
            )
        )
        rd_restored = await runtime.transfer_read_file(h_restored, "app/main.py")
        assert rd_restored["content"] == "print('hi')"

        # 7. Backend with fork=None & archive=False fails closed on fork & snapshot!
        h_nf = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_nf_1",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="no_fork_box",
            )
        )
        with pytest.raises(MachineUnsupportedError):
            await runtime.fork_machine(
                h_nf,
                target_machine_id="mc_nf_2",
                target_namespace="ns1",
                target_resource_group_id="rg1",
            )
        with pytest.raises(MachineUnsupportedError):
            await runtime.create_snapshot(h_nf)

        # 8. Contract-faithful Layer-3 ProcessManager operations via fake SDK!
        spawn_res = await runtime.process_operation(
            h_vm,
            action="spawn",
            params={"cmd": ["python3", "-m", "http.server"], "pty": True, "stdin": True},
        )
        assert spawn_res["process_id"] == "proc_1"
        assert spawn_res["pty"] is True
        list_res = await runtime.process_operation(h_vm, action="list")
        assert list_res["processes"][0]["id"] == "proc_1"
        insp_res = await runtime.process_operation(
            h_vm, action="inspect", params={"process_id": "proc_1"}
        )
        assert insp_res["state"] == "running"
        in_res = await runtime.process_operation(
            h_vm, action="input", params={"process_id": "proc_1", "data": "hi\n"}
        )
        assert in_res["written"] == 3
        pipe_res = await runtime.process_operation(
            h_vm,
            action="spawn",
            params={"cmd": ["cat"], "pty": False, "stdin": True},
        )
        assert pipe_res["pty"] is False
        pipe_in = await runtime.process_operation(
            h_vm,
            action="input",
            params={"process_id": pipe_res["process_id"], "data": "eof\n", "close": True},
        )
        assert pipe_in["written"] == 4
        out_res = await runtime.process_operation(
            h_vm, action="output_read", params={"process_id": "proc_1", "cursor": "c0"}
        )
        assert out_res["data"] == "hello-proc"
        assert out_res["after"] == "c1"
        screen_res = await runtime.process_operation(
            h_vm, action="terminal_screen", params={"process_id": "proc_1"}
        )
        assert "$ echo hi" in screen_res["screen"]
        tail_res = await runtime.process_operation(
            h_vm, action="terminal_tail", params={"process_id": "proc_1", "lines": 10}
        )
        assert tail_res["tail"] == "hi"
        wait_res = await runtime.process_operation(
            h_vm, action="wait", params={"process_id": "proc_1", "timeout_seconds": 5}
        )
        assert wait_res["exit_code"] == 0
        assert any(
            op == "spawn" and payload["pty"] == (80, 24) for op, payload in fake.process_calls
        )
        assert any(op == "close_stdin" for op, _ in fake.process_calls)
    finally:
        await runtime.aclose()
        await http_client.aclose()


def test_snapshots_sanitize_tar_bytes_malicious_and_hygiene_exclusions() -> None:
    """sanitize_tar_bytes rejects traversal/escaping symlinks and strips tunnels/OAR/FIFOs."""
    from kaly.machine.backend import SnapshotError

    # 1. Traversal, absolute paths, and escaping symlinks fail closed with SnapshotError.
    for bad_name, is_sym in (
        ("../escape.txt", False),
        ("/etc/passwd", False),
        ("link_out", True),
    ):
        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_buf, mode="w") as tf:
            info = tarfile.TarInfo(name=bad_name)
            if is_sym:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/shadow"
                tf.addfile(info)
            else:
                info.size = 4
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(b"evil"))
        with pytest.raises(SnapshotError):
            sanitize_tar_bytes(bad_buf.getvalue())

    # 2. Ephemeral OAR/tunnel dirs and special FIFOs are stripped cleanly; user files survive.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in (
            ("src/app.py", b"print('ok')"),
            ("tunnels/tok.key", b"secret"),
            ("harness-sessions/s1/state.json", b"{}"),
            ("custom-oar/s2/log", b"log"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
        fifo = tarfile.TarInfo(name="proxy.sock")
        fifo.type = tarfile.FIFOTYPE
        tf.addfile(fifo)

    clean, kept, excluded = sanitize_tar_bytes(
        buf.getvalue(), exclude_prefixes=("custom-oar",)
    )
    assert kept == 1
    assert excluded == 4
    with tarfile.open(fileobj=io.BytesIO(clean), mode="r:") as tf:
        assert tf.getnames() == ["src/app.py"]


def test_project_machine_capabilities_passes_opensol_raw_and_never_forbids_extras() -> None:
    raw_caps = {
        "backend_name": "future_vendor_2027",
        "backend": {"sandboxes": "forbidden", "connection": "required", "experimental_gpu": True},
        "sandbox_manager": {
            "sandbox": {
                "stop": {"preserves_memory": True},
                "set_timeout": True,
                "port_exposure": True,
                "fork": {"preserves_memory": True, "supports_immutable_point": True},
                "future_field": "kept-verbatim",
            }
        },
        "connection": {
            "stdin": {"content": "bytes", "max_bytes": None},
            "cancellation": "request_target_termination",
            "timeout": True,
            "transfer": {"file": True, "archive": True},
        },
        "process_manager": _process_manager_caps(),
    }
    caps = project_machine_capabilities(raw_caps, ownership_mode="managed")
    assert caps.sleep_behavior == "hibernate_on_idle"
    assert caps.fork_fidelity == "memory_and_fs"
    # OpenSOL lacks native immutable memory_and_fs snapshot API; archive -> filesystem_only.
    assert caps.snapshot_fidelity == "filesystem_only"
    assert caps.files.via == "opensol_transfer"
    assert caps.files.supports_list is False
    assert caps.processes["enabled"] is True
    assert caps.opensol_raw["sandbox_manager"]["sandbox"]["future_field"] == "kept-verbatim"
    rt = MachineCapabilities.from_dict(caps.to_dict())
    assert rt.opensol_raw["backend"]["experimental_gpu"] is True
    assert rt.fork_fidelity == "memory_and_fs"


@pytest.mark.asyncio
async def test_explicit_local_profile_inherits_worker_default_roots(tmp_path: Path) -> None:
    """Explicit local_uds profiles with local_root=None inherit worker default_local_root."""
    default_local_root = tmp_path / "worker-machines"
    default_oar_root = tmp_path / "worker-oar-sessions"
    runtime = OpenSolMachineRuntime(
        default_local_root=str(default_local_root),
        default_oar_sessions_root=str(default_oar_root),
    )
    explicit_profile = MachineBackendProfile(
        profile_id="mp_kapy_local_default",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="local_uds"),
        local_root=None,
    )
    try:
        handle = await runtime.create(
            MachineCreateSpec(
                machine_id="m_inherit_root",
                namespace="ns_default",
                resource_group_id="rg_default",
                backend_type="local",
                ownership_mode="managed",
                profile=explicit_profile,
            )
        )
        assert handle.local_layout is not None
        expected_root = default_local_root.resolve()
        assert Path(handle.local_layout["root_dir"]).is_relative_to(expected_root)
        assert Path(handle.local_layout["workspace_dir"]).is_relative_to(expected_root)
        assert Path(handle.local_layout["runtime_dir"]).is_relative_to(expected_root)
        assert handle.local_layout["oar_sessions_root"] == str(default_oar_root.resolve())
        await runtime.destroy(handle)
    finally:
        await runtime.aclose()


# ---------------------------------------------------------------------------
# 5. Round 3 Hardening: Scoped Eviction, Destroy Retry, SSH Forward, Pending->Stopped,
#    RO Mode Intersection, Daemon File Fallbacks, Process Signal/Wait, KeepAwake(0)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scoped_revocation_and_tombstone_preserve_boot_cross_rg_and_gc_credentials() -> None:
    """P0-1: Scoped revocation/tombstone never wipes unrelated tenants, boot profiles, or GC."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_prof = MachineBackendProfile(
        profile_id="boot-e2b",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rg_a_prof = MachineBackendProfile(
        profile_id="prof-rg-a",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "secret-rg-a"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rg_b_prof = MachineBackendProfile(
        profile_id="prof-rg-b",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "secret-rg-b"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"e2b": boot_prof}, opensol_module=fake)
    try:
        h_a = await runtime.create(
            MachineCreateSpec(
                machine_id="m_rg_a",
                namespace="ns1",
                resource_group_id="rg_a",
                backend_type="e2b",
                profile=rg_a_prof,
            )
        )
        h_b = await runtime.create(
            MachineCreateSpec(
                machine_id="m_rg_b",
                namespace="ns1",
                resource_group_id="rg_b",
                backend_type="e2b",
                profile=rg_b_prof,
            )
        )
        assert runtime.pool_size == 2

        # 1. Scoped revocation for rg_a evicts ONLY rg_a; rg_b pool stays warm (no re-creation)!
        evicted_a = runtime.evict_credentials(resource_group_ids=["rg_a"])
        assert evicted_a == 1
        assert runtime.pool_size == 1
        creations_before = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == creations_before

        # Empty-scope revocation (e.g. channel with no machines) evicts NOTHING!
        assert runtime.evict_credentials(resource_group_ids=[], machine_ids=[]) == 0
        assert runtime.pool_size == 1

        # 2. Tombstone for rg_b (preserve_gc_profiles=True) evicts rg_b pool handle while
        #    retaining its profile binding so Stage-3 GC destroy() succeeds with rg_b's api_key!
        evicted_b = runtime.evict_credentials(
            resource_group_ids=["rg_b"],
            machine_ids=[h_b.machine_id],
            preserve_gc_profiles=True,
        )
        assert evicted_b == 1
        assert runtime.pool_size == 0
        creations_before_gc = len(fake.backend_creations)
        await runtime.destroy(h_b)
        assert len(fake.backend_creations) == creations_before_gc + 1
        assert fake.backend_creations[-1][1]["api_key"] == "secret-rg-b"

        # 3. Boot-registered profile remains usable even after global eviction!
        runtime.evict_credentials()
        h_boot = await runtime.create(
            MachineCreateSpec(
                machine_id="m_boot_after_evict",
                namespace="ns1",
                resource_group_id="rg_c",
                backend_type="e2b",
            )
        )
        assert h_boot.sandbox_id is not None
        assert fake.backend_creations[-1][1]["api_key"] == "boot-key"
        # h_a still destroys cleanly via boot profile fallback or cleanup
        await runtime.destroy(h_boot)
        runtime.bind_machine_profile(h_a.machine_id, rg_a_prof)
        await runtime.destroy(h_a)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_destroy_preserves_profile_on_transient_failure_and_start_compensates() -> None:
    """P1-4 & P3-5: destroy() retains credentials on transient failure; start() failure deletes."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    prof = MachineBackendProfile(
        profile_id="prof-transient",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "retry-secret-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(opensol_module=fake)
    try:
        h = await runtime.create(
            MachineCreateSpec(
                machine_id="m_retry_del",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
                profile=prof,
            )
        )
        assert h.sandbox_id is not None
        fake.destroy_error_by_sid[h.sandbox_id] = [_FakeTransportError("transient net drop")]

        with pytest.raises(MachineUnavailableError):
            await runtime.destroy(h)

        # Retry destroy() MUST still have prof's credentials and delete cleanly!
        await runtime.destroy(h)
        assert h.sandbox_id in fake.destroy_calls

        # P3-5: If sandbox.start() fails during create(), compensating sandbox.delete() runs!
        fake.initial_state_by_backend["e2b"] = "stopped"
        fake.start_error_by_backend["e2b"] = _FakeBackendError("start boom")
        destroy_before = len(fake.destroy_calls)
        with pytest.raises(MachineUnavailableError):
            await runtime.create(
                MachineCreateSpec(
                    machine_id="m_start_fail",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="e2b",
                    profile=prof,
                )
            )
        assert len(fake.destroy_calls) == destroy_before + 1
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_ensure_ssh_forward_validation_config_file_program_and_stderr_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-5: SSH forward rejects option injection, passes '--', honors program/config_file."""
    from kaly.machine._opensol_daemon import ensure_ssh_forward

    # 1. Option injection via leading '-' and control chars rejected BEFORE spawning anything.
    h_bad = MachineHandle(
        machine_id="m_bad",
        backend_type="ssh",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="attached",
    )
    for bad_dest in ("-oProxyCommand=evil", "user@host\n-oEvil=1", "user@host -N"):
        prof_bad = MachineBackendProfile(
            profile_id="ssh-bad",
            backend="ssh",
            ownership_mode="attached",
            opensol_config={"destination": bad_dest},
            daemon_dial=DaemonDialConfig(mode="ssh_forward", port=8780, control_token="tok"),
        )
        with pytest.raises(MachineConfigError):
            await ensure_ssh_forward(
                handle=h_bad,
                profile=prof_bad,
                token="tok",
                ssh_forward_procs={},
                daemon_caps_by_machine={},
                daemon_lock=asyncio.Lock(),
            )

    # 2. Valid destination honors program, config_file (-F), '--', and drains stderr continuously.
    spawned_argv: list[str] = []
    stderr_drained = asyncio.Event()

    class _FakeStderr:
        def __init__(self) -> None:
            self._chunks = [b"warn 1\n", b"warn 2\n", b""]

        async def read(self, _n: int) -> bytes:
            chunk = self._chunks.pop(0) if self._chunks else b""
            if not chunk:
                stderr_drained.set()
            return chunk

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 42424
            self.returncode: int | None = None
            self.stderr = _FakeStderr()

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return 0

    async def _fake_exec(*argv: Any, **_kw: Any) -> _FakeProc:
        spawned_argv.extend(str(a) for a in argv)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    async def _health_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/capabilities":
            return httpx.Response(
                200,
                json={
                    "app_name": "kaly-machine",
                    "tunnel": {"enabled": True, "proxy_uds_enabled": False},
                    "files": {"enabled": True, "mode": "rw"},
                    "oar": {"enabled": False},
                },
            )
        return httpx.Response(404)

    prof_ok = MachineBackendProfile(
        profile_id="ssh-ok",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={
            "destination": "dev@gpu.internal",
            "port": 2222,
            "identity_file": "/keys/id_ed25519",
            "config_file": "/etc/ssh/custom_config",
            "program": "/usr/local/bin/ssh-custom",
        },
        daemon_dial=DaemonDialConfig(mode="ssh_forward", port=8780, control_token="tok"),
    )
    h_ok = MachineHandle(
        machine_id="m_ssh_ok",
        backend_type="ssh",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="attached",
    )
    procs: dict[str, Any] = {}
    caps_map: dict[str, Any] = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_health_handler)) as hc:
        ep = await ensure_ssh_forward(
            handle=h_ok,
            profile=prof_ok,
            token="tok",
            ssh_forward_procs=procs,
            daemon_caps_by_machine=caps_map,
            daemon_lock=asyncio.Lock(),
            http_client=hc,
        )
        assert ep.dial_mode == "ssh_forward"
        assert spawned_argv[0] == "/usr/local/bin/ssh-custom"
        assert "-F" in spawned_argv
        assert spawned_argv[spawned_argv.index("-F") + 1] == "/etc/ssh/custom_config"
        assert "-i" in spawned_argv
        assert "--" in spawned_argv
        assert spawned_argv[spawned_argv.index("--") + 1] == "dev@gpu.internal"
        await asyncio.wait_for(stderr_drained.wait(), timeout=2.0)
        for managed in procs.values():
            if managed.stderr_task is not None:
                await managed.stderr_task


@pytest.mark.asyncio
async def test_acquire_wakes_pending_to_stopped_and_immediate_ephemeral_heartbeat() -> None:
    """P1-8: acquire() wakes pending->stopped sandboxes & touches last_used_at before sleeping."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    heartbeats: list[str] = []
    hb_event = asyncio.Event()

    async def _on_hb(mid: str) -> None:
        heartbeats.append(mid)
        hb_event.set()

    vm_prof = MachineBackendProfile(
        profile_id="vm-p18",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_prof},
        opensol_module=fake,
        readiness_poll_interval=0.01,
        default_lease_keepalive_interval=30.0,  # Long interval proves immediate touch BEFORE sleep!
        on_lease_heartbeat=_on_hb,
    )
    try:
        h = await runtime.create(
            MachineCreateSpec(
                machine_id="m_p18",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        assert h.sandbox_id is not None
        # Sequence: initial inspect -> "pending", poll -> "stopped" -> triggers start() -> "running"
        fake.inspect_states_by_sid[h.sandbox_id] = ["pending", "stopped"]
        starts_before = len(fake.start_calls)

        lease = await runtime.acquire(h, enable_keepalive=True)
        try:
            assert len(fake.start_calls) == starts_before + 1
            # Heartbeat MUST fire immediately without waiting 30s!
            await asyncio.wait_for(hb_event.wait(), timeout=2.0)
            assert heartbeats == ["m_p18"]
        finally:
            await lease.release()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_daemon_files_mode_ro_intersection_fallbacks_and_413_transfer() -> None:
    """P1-3 & P2-5: RO intersection, daemon files fallback, X-File-Size, 413, RO 403."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from kaly.gateway.errors import GatewayHTTPError
    from kaly.worker.machine_rpc import LocalMachineCommandDispatcher

    fake = _FakeOpenSolModule(_sample_descriptors())
    state = {"files_enabled": True, "write_hits": 0}

    class _MockDaemonHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/v1/capabilities"):
                body = json.dumps(
                    {
                        "app_name": "kaly-machine",
                        "tunnel": {"enabled": True, "proxy_uds_enabled": False},
                        "files": (
                            {"enabled": True, "mode": "rw"}
                            if state["files_enabled"]
                            else {"enabled": False}
                        ),
                        "oar": {"enabled": False},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/v1/files/read"):
                body = b"hello"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("X-File-Size", "50")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/v1/files/download"):
                body = b"A" * 256 if "huge.bin" in self.path else b"tiny"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.end_headers()

        def do_PUT(self) -> None:
            state["write_hits"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"path":"x","bytes_written":1}')

        def do_POST(self) -> None:
            state["write_hits"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"path":"x","bytes_written":1}')

    srv = HTTPServer(("127.0.0.1", 0), _MockDaemonHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    ro_daemon_prof = MachineBackendProfile(
        profile_id="e2b-ro-daemon",
        backend="e2b",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=f"http://127.0.0.1:{port}",
            control_token="tok",
            files_mode="ro",
        ),
    )
    fallback_prof = MachineBackendProfile(
        profile_id="e2b-fallback",
        backend="e2b",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=f"http://127.0.0.1:{port}",
            control_token="tok",
            files_mode="rw",
        ),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"e2b": ro_daemon_prof},
        opensol_module=fake,
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    ka = KeepAwakeManager()
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=ka,
        max_binary_bytes=64,
    )
    try:
        # 1. Profile files_mode="ro" intersects remote daemon files.mode="rw" -> effective "ro"!
        h_ro = await runtime.create(
            MachineCreateSpec(
                machine_id="m_ro_daemon",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
                profile=ro_daemon_prof,
            )
        )
        # Dial populates live daemon caps (mode="rw"), intersected with profile "ro" -> "ro"!
        await runtime.get_control_endpoint(h_ro)
        caps_ro = runtime.capabilities("e2b", machine_id=h_ro.machine_id)
        assert caps_ro.files.via == "machine_daemon"
        assert caps_ro.files.mode == "ro"

        # write_file and upload_file MUST fail closed with 403 WITHOUT hitting daemon!
        with pytest.raises(GatewayHTTPError) as w_exc:
            await dispatcher.write_file(
                machine_id=h_ro.machine_id,
                machine_ref=h_ro.to_machine_ref(),
                backend_type="e2b",
                path="blocked.txt",
                content="nope",
            )
        assert w_exc.value.status_code == 403
        with pytest.raises(GatewayHTTPError) as u_exc:
            await dispatcher.upload_file(
                machine_id=h_ro.machine_id,
                machine_ref=h_ro.to_machine_ref(),
                backend_type="e2b",
                path="blocked.bin",
                content=b"nope",
            )
        assert u_exc.value.status_code == 403
        assert state["write_hits"] == 0

        # 2. Daemon read_file honors X-File-Size & truncated=True; oversized download -> 413!
        d_read = await dispatcher.read_file(
            machine_id=h_ro.machine_id,
            machine_ref=h_ro.to_machine_ref(),
            backend_type="e2b",
            path="big.txt",
            offset=0,
            limit=5,
        )
        assert d_read["content"] == "hello"
        assert d_read["size"] == 50
        assert d_read["truncated"] is True

        # Small download returns sanitized Content-Disposition; oversized returns 413!
        small_dl = await dispatcher.download_file(
            machine_id=h_ro.machine_id,
            machine_ref=h_ro.to_machine_ref(),
            backend_type="e2b",
            path='evil"\r\nname.txt',
        )
        assert small_dl["content"] == b"tiny"
        assert "\r" not in small_dl["content_disposition"]
        assert "\n" not in small_dl["content_disposition"]
        assert 'filename="evil_name.txt"' in small_dl["content_disposition"]

        with pytest.raises(GatewayHTTPError) as dl_exc:
            await dispatcher.download_file(
                machine_id=h_ro.machine_id,
                machine_ref=h_ro.to_machine_ref(),
                backend_type="e2b",
                path="huge.bin",
            )
        assert dl_exc.value.status_code == 413

        # 3. Daemon with files.enabled=False falls back to opensol_transfer seamlessly!
        state["files_enabled"] = False
        h_fb = await runtime.create(
            MachineCreateSpec(
                machine_id="m_fb_transfer",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
                profile=fallback_prof,
            )
        )
        assert h_fb.sandbox_id is not None
        fake.files_by_sandbox[("e2b", h_fb.sandbox_id)] = {
            "/workspace/doc.txt": b"0123456789abcdef"
        }
        fb_read = await dispatcher.read_file(
            machine_id=h_fb.machine_id,
            machine_ref=h_fb.to_machine_ref(),
            backend_type="e2b",
            path="doc.txt",
            offset=2,
            limit=4,
        )
        assert fb_read["content"] == "2345"
        assert fb_read["size"] == 16
        assert fb_read["truncated"] is True

        fb_dl = await dispatcher.download_file(
            machine_id=h_fb.machine_id,
            machine_ref=h_fb.to_machine_ref(),
            backend_type="e2b",
            path="doc.txt",
        )
        assert fb_dl["content"] == b"0123456789abcdef"
        assert 'filename="doc.txt"' in fb_dl["content_disposition"]
    finally:
        await ka.aclose()
        await registry.aclose()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_process_operation_signal_wait_timeout_unsupported_and_param_validation() -> None:
    """P2-4 & P2-5: Layer-3 process_operation signal/wait timeout/unsupported/param errors."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    vm_prof = MachineBackendProfile(
        profile_id="vm-proc-ops",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_prof}, opensol_module=fake
    )
    try:
        h = await runtime.create(
            MachineCreateSpec(
                machine_id="m_proc_ops",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        # signal success
        sig_res = await runtime.process_operation(
            h, action="signal", params={"process_id": "proc_1", "signal": 15}
        )
        assert sig_res == {"process_id": "proc_1", "signal": 15}

        # signal UnsupportedError -> MachineUnsupportedError
        fake.signal_error = _FakeUnsupportedError("signal unsupported")
        with pytest.raises(MachineUnsupportedError):
            await runtime.process_operation(
                h, action="signal", params={"process_id": "proc_1", "signal": 9}
            )
        fake.signal_error = None

        # wait TimeoutError -> structured timed_out=True dict!
        fake.wait_error = _FakeTimeoutError("wait timed out")
        wait_res = await runtime.process_operation(
            h, action="wait", params={"process_id": "proc_1", "timeout_seconds": 0.5}
        )
        assert wait_res == {
            "process_id": "proc_1",
            "timed_out": True,
            "exit_code": None,
            "signal": None,
            "native_result": None,
        }
        fake.wait_error = None

        # Invalid params fail cleanly with MachineConfigError before hitting OpenSOL!
        with pytest.raises(MachineConfigError):
            await runtime.process_operation(
                h, action="signal", params={"process_id": "proc_1", "signal": True}
            )
        with pytest.raises(MachineConfigError):
            await runtime.process_operation(
                h, action="wait", params={"process_id": "proc_1", "timeout_seconds": -1}
            )
        with pytest.raises(MachineConfigError):
            await runtime.process_operation(
                h, action="output_read", params={"process_id": "proc_1", "direction": "sideways"}
            )
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_keep_awake_zero_does_not_wake_stopped_sandbox_and_prunes_locks() -> None:
    """P2-4: keep_awake(0) never wakes stopped sandboxes; idle locks & expired leases prune."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    e2b_prof = MachineBackendProfile(
        profile_id="e2b-ka-zero",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"e2b": e2b_prof}, opensol_module=fake)
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    ka = KeepAwakeManager(max_keep_awake_seconds=3600)
    try:
        h = await runtime.create(
            MachineCreateSpec(
                machine_id="m_ka_stopped",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        assert h.sandbox_id is not None
        backend = registry.get("e2b")
        # Stop the sandbox; keep_awake(0) MUST NOT wake it or call set_timeout!
        fake.sandboxes[("e2b", h.sandbox_id)]["state"] = "stopped"
        timeouts_before = len(fake.set_timeout_calls)
        starts_before = len(fake.start_calls)
        state = await ka.keep_awake(backend, h, requested_ttl_seconds=0)
        assert state.supported is True
        assert state.awake_until is None
        assert len(fake.start_calls) == starts_before
        assert len(fake.set_timeout_calls) == timeouts_before

        # Running sandbox: keep_awake(1800) creates lease, replace_before skips newer lease,
        # keep_awake(0) resets native set_timeout(default_idle_sleep_seconds=300.0) & prunes locks!
        fake.sandboxes[("e2b", h.sandbox_id)]["state"] = "running"
        t_before = datetime.now(UTC)
        state2 = await ka.keep_awake(backend, h, requested_ttl_seconds=1800)
        assert state2.awake_until is not None
        assert fake.set_timeout_calls[-1] == (h.sandbox_id, 1800.0)
        assert await ka.cancel(h.machine_id, if_created_before=t_before) is False
        assert ka.get_state(h.machine_id) is not None

        # Non-owning worker cancel early return MUST prune per-machine lock (zero lock leak!)
        assert await ka.cancel("m_unowned_worker", if_created_before=datetime.now(UTC)) is False
        assert ka.tracked_lock_count == 1  # only h.machine_id remains locked/leased

        # Running sandbox keep_awake(0) calls set_timeout(300.0) (NOT 1800!) and prunes lock
        timeouts_running_before = len(fake.set_timeout_calls)
        cancelled_state = await ka.keep_awake(backend, h, requested_ttl_seconds=0)
        assert cancelled_state.supported is True
        assert cancelled_state.awake_until is None
        assert len(fake.set_timeout_calls) == timeouts_running_before + 1
        assert fake.set_timeout_calls[-1] == (h.sandbox_id, 300.0)
        assert ka.get_state(h.machine_id) is None
        assert ka.tracked_lock_count == 0
        assert ka.lock_waiter_count == 0

        # Gate keep_alive on an asyncio.Event so concurrent callers genuinely queue behind the
        # per-machine lock, exercising _lock_waiters refcounting before cleanup!
        gate_entered = asyncio.Event()
        gate_release = asyncio.Event()
        orig_keep_alive = backend.keep_alive
        gated_once = False

        async def _gated_keep_alive(
            handle_arg: MachineHandle, *, ttl_seconds: int | None = None
        ) -> None:
            nonlocal gated_once
            if not gated_once:
                gated_once = True
                gate_entered.set()
                await gate_release.wait()
            await orig_keep_alive(handle_arg, ttl_seconds=ttl_seconds)

        backend.keep_alive = _gated_keep_alive  # type: ignore[method-assign]
        t1 = asyncio.create_task(ka.keep_awake(backend, h, requested_ttl_seconds=200))
        await asyncio.wait_for(gate_entered.wait(), timeout=2.0)
        t2 = asyncio.create_task(ka.keep_awake(backend, h, requested_ttl_seconds=400))
        t3 = asyncio.create_task(ka.cancel(h.machine_id))
        # Yield to event loop so t2 and t3 enter _hold_machine_lock and queue behind t1
        for _ in range(5):
            await asyncio.sleep(0)
        assert ka.lock_waiter_count == 3
        gate_release.set()
        await asyncio.gather(t1, t2, t3)
        backend.keep_alive = orig_keep_alive  # type: ignore[method-assign]
        await ka.cancel(h.machine_id)
        assert ka.tracked_lock_count == 0
        assert ka.lock_waiter_count == 0
    finally:
        await ka.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_scoped_eviction_destroy_pool_cleanup_boot_collision_and_shared_profiles(
    tmp_path: Path,
) -> None:
    """P1-4 & P2-9: behavioral verification of scoped eviction, boot rotation & pool cleanup."""
    descs = _sample_descriptors()
    descs["local"] = {
        "name": "local",
        "capabilities": {"sandboxes": "none", "connection": "forbidden", "processes": "none"},
        "sandbox_manager": None,
        "connection": {"exec": True, "shell": True, "transfer": {"file": True, "archive": True}},
        "process_manager": None,
    }
    fake = _FakeOpenSolModule(descs)
    boot_e2b = MachineBackendProfile(
        profile_id="e2b-profile",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    boot_local = MachineBackendProfile(
        profile_id="local-profile",
        backend="local",
        ownership_mode="managed",
        local_root=str(tmp_path / "local_ws"),
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"e2b": boot_e2b, "local": boot_local},
        opensol_module=fake,
        default_local_root=str(tmp_path / "local_ws"),
    )
    try:
        # 1. Runtime-registered shared profile (boot_registered=False) bound to an actual machine
        #    in evicted ns_col: tenant eviction drops its pool entry, yet shared_prof survives so
        #    a fresh machine in ns_other referencing profile_id="shared-runtime-e2b" still works!
        shared_prof = MachineBackendProfile(
            profile_id="shared-runtime-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "shared-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(shared_prof, default_for_backend=False, boot_registered=False)
        h_shared_col = await runtime.create(
            MachineCreateSpec(
                machine_id="m_shared_col",
                namespace="ns_col",
                resource_group_id="rg_col",
                backend_type="e2b",
                profile=shared_prof,
            )
        )

        # 2. Tenant machine with SAME profile_id as boot ("e2b-profile") but DIFFERENT api_key
        tenant_colliding = MachineBackendProfile(
            profile_id="e2b-profile",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "tenant-secret-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_col = await runtime.create(
            MachineCreateSpec(
                machine_id="m_col",
                namespace="ns_col",
                resource_group_id="rg_col",
                backend_type="e2b",
                profile=tenant_colliding,
            )
        )
        # Namespace eviction drops both colliding & shared pool entries while keeping boot & shared!
        evicted = runtime.evict_credentials(namespace="ns_col")
        assert evicted >= 2
        assert runtime.pool_size == 0

        # Verify shared_prof survived ns_col eviction without re-registering (profile=None!)
        creations_before_shared = len(fake.backend_creations)
        h_shared_other = await runtime.create(
            MachineCreateSpec(
                machine_id="m_shared_other",
                namespace="ns_other",
                resource_group_id="rg_other",
                backend_type="e2b",
            )
        )
        # Default backend resolved to boot-key; now inspect a handle referencing shared_prof
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "boot-key"})
        h_shared_ref = MachineHandle(
            machine_id="m_shared_other_ref",
            backend_type="e2b",
            namespace="ns_other",
            resource_group_id="rg_other",
            ownership_mode="managed",
            profile_id="shared-runtime-e2b",
            sandbox_id=h_shared_col.sandbox_id,
        )
        await runtime.inspect(h_shared_ref)
        assert len(fake.backend_creations) == creations_before_shared + 2
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "shared-key"})

        # 3. Replacing an existing boot profile_id with boot_registered=False demotes boot status
        #    and updates credentials, so previously bound machines stop using "boot-key" and
        #    immediately switch to "boot-key-v2"!
        boot_e2b_v2 = MachineBackendProfile(
            profile_id="e2b-profile",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "boot-key-v2"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(boot_e2b_v2, default_for_backend=False, boot_registered=False)
        creations_before_rot = len(fake.backend_creations)
        await runtime.inspect(h_shared_other)
        assert len(fake.backend_creations) == creations_before_rot + 1
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "boot-key-v2"})

        # 4. Per-machine rotation reusing shared profile_id (FP_T1 -> FP_T2) MUST NOT wipe the
        #    unrelated shared profile (FP_SHARED != FP_T1)!
        t1_prof = MachineBackendProfile(
            profile_id="shared-runtime-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "tenant-rot-1"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        t2_prof = MachineBackendProfile(
            profile_id="shared-runtime-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "tenant-rot-2"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_rot = await runtime.create(
            MachineCreateSpec(
                machine_id="m_rot_shared_id",
                namespace="ns_rot",
                resource_group_id="rg_rot",
                backend_type="e2b",
                profile=t1_prof,
            )
        )
        runtime.bind_machine_profile(
            h_rot.machine_id, t2_prof, namespace="ns_rot", resource_group_id="rg_rot"
        )
        # Shared profile "shared-runtime-e2b" (shared-key) MUST stay pooled & resolve for unbound
        # handles (P2-1(a): per-machine t1_prof never evicted shared-key's pool entry)!
        runtime.evict_credentials(machine_ids=(h_rot.machine_id,))
        creations_before_shared_cache = len(fake.backend_creations)
        await runtime.inspect(h_shared_ref)
        assert len(fake.backend_creations) == creations_before_shared_cache
        # Clearing the pool (preserve_gc_profiles=True) confirms shared-key is still registered!
        runtime.evict_all(preserve_gc_profiles=True)
        await runtime.inspect(h_shared_ref)
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "shared-key"})

        # 5. Unscoped evict_all(preserve_gc_profiles=True) clears pool while keeping shared/bound
        #    profiles intact for Stage-3 GC destroy(), then destroy() evicts its orphaned entry!
        tomb_prof = MachineBackendProfile(
            profile_id="tomb-ephemeral-prof",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "tomb-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_tomb = await runtime.create(
            MachineCreateSpec(
                machine_id="m_tomb",
                namespace="ns_tomb",
                resource_group_id="rg_tomb",
                backend_type="e2b",
                profile=tomb_prof,
            )
        )
        assert runtime.evict_all(preserve_gc_profiles=True) >= 1
        assert runtime.pool_size == 0
        # Stage-3 GC destroy() succeeds using preserved tomb-key, then leaves pool_size == 0!
        await runtime.destroy(h_tomb)
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "tomb-key"})
        assert runtime.pool_size == 0
        # Shared profile STILL resolves after evict_all(preserve_gc_profiles=True)!
        await runtime.inspect(h_shared_ref)
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "shared-key"})

        # 6. Failed create() MUST evict its orphaned ephemeral pool entry!
        pool_before_fail = runtime.pool_size
        ephem_fail_prof = MachineBackendProfile(
            profile_id="ephem-fail-create",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "ephem-fail-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        fake.create_error_by_backend["e2b"] = _FakeBackendError("quota exceeded")
        try:
            with pytest.raises(MachineUnavailableError):
                await runtime.create(
                    MachineCreateSpec(
                        machine_id="m_fail_create",
                        namespace="ns_fail",
                        resource_group_id="rg_fail",
                        backend_type="e2b",
                        profile=ephem_fail_prof,
                    )
                )
        finally:
            fake.create_error_by_backend.pop("e2b", None)
        assert runtime.pool_size == pool_before_fail

        # 7. Local destroy(), detach(), and NotFoundError-during-destroy() ALL evict orphaned pool!
        ephem_local_prof = MachineBackendProfile(
            profile_id="ephem-local-prof",
            backend="local",
            ownership_mode="managed",
            opensol_config={"tag": "local-ephem"},
            local_root=str(tmp_path / "local_ws"),
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_loc = await runtime.create(
            MachineCreateSpec(
                machine_id="m_loc_ephem",
                namespace="ns_loc",
                resource_group_id="rg_loc",
                backend_type="local",
                profile=ephem_local_prof,
            )
        )
        assert runtime.pool_size == pool_before_fail + 1
        await runtime.destroy(h_loc)
        assert runtime.pool_size == pool_before_fail

        ephem_att_prof = MachineBackendProfile(
            profile_id="ephem-att-ssh",
            backend="ssh",
            ownership_mode="attached",
            opensol_config={"destination": "user@127.0.0.1", "tag": "att-ephem"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_att = await runtime.create(
            MachineCreateSpec(
                machine_id="m_att_ephem",
                namespace="ns_att",
                resource_group_id="rg_att",
                backend_type="ssh",
                ownership_mode="attached",
                profile=ephem_att_prof,
            )
        )
        assert runtime.pool_size == pool_before_fail + 1
        await runtime.detach(h_att)
        assert runtime.pool_size == pool_before_fail

        ephem_nf_prof = MachineBackendProfile(
            profile_id="ephem-nf-destroy",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "nf-destroy-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_nf = await runtime.create(
            MachineCreateSpec(
                machine_id="m_nf_destroy",
                namespace="ns_nf",
                resource_group_id="rg_nf",
                backend_type="e2b",
                profile=ephem_nf_prof,
            )
        )
        assert h_nf.sandbox_id is not None
        assert runtime.pool_size == pool_before_fail + 1
        # Externally vanish sandbox so destroy() hits NotFoundError path -> still cleans pool!
        fake.sandboxes.pop(("e2b", h_nf.sandbox_id), None)
        await runtime.destroy(h_nf)
        assert runtime.pool_size == pool_before_fail

        # Cleanup remaining test sandboxes
        runtime.bind_machine_profile(
            h_col.machine_id, tenant_colliding, namespace="ns_col", resource_group_id="rg_col"
        )
        await runtime.destroy(h_col)
        await runtime.destroy(h_shared_col)
        await runtime.destroy(h_shared_other)
        await runtime.destroy(h_rot)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_ssh_forward_timeout_and_cancellation_cleanup(tmp_path: Path) -> None:
    """P1-4 & P2-5: ssh_forward timeout/cancellation clean up child PGID (ProcessLookupError)."""
    from kaly.machine._opensol_daemon import ensure_ssh_forward

    pid_file = tmp_path / "ssh_child.pid"
    fake_ssh = tmp_path / "hang_ssh.sh"
    fake_ssh.write_text(
        f"#!/bin/sh\necho $$ > '{pid_file}'\necho 'ssh_diag_refused' >&2\nsleep 30\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    prof = MachineBackendProfile(
        profile_id="ssh-timeout",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "user@127.0.0.1", "program": str(fake_ssh)},
        readiness_timeout_seconds=0.5,
        daemon_dial=DaemonDialConfig(
            mode="ssh_forward",
            port=18780,
            control_token="tok",
        ),
    )
    handle = MachineHandle(
        machine_id="m_ssh_to",
        backend_type="ssh",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="attached",
    )
    procs: dict[str, Any] = {}
    caps_map: dict[str, Any] = {}
    dlock = asyncio.Lock()
    async def _assert_pgid_gone(pgid: int, *, max_wait_seconds: float = 1.0) -> None:
        deadline = time.monotonic() + max_wait_seconds
        while True:
            try:
                os.kill(-pgid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= deadline:
                pytest.fail(f"Process group -{pgid} still alive after {max_wait_seconds:.2f}s")
            await asyncio.sleep(0.01)

    with pytest.raises(MachineUnavailableError, match="ssh_diag_refused"):
        await ensure_ssh_forward(
            handle=handle,
            profile=prof,
            token="tok",
            daemon_lock=dlock,
            ssh_forward_procs=procs,
            daemon_caps_by_machine=caps_map,
        )
    assert "m_ssh_to" not in procs
    pgid_timeout = int(pid_file.read_text(encoding="utf-8").strip())
    await _assert_pgid_gone(pgid_timeout)

    # Caller cancellation during readiness loop terminates the child SSH process group cleanly
    pid_file.unlink()
    prof_slow = MachineBackendProfile(
        profile_id="ssh-cancel",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "user@127.0.0.1", "program": str(fake_ssh)},
        readiness_timeout_seconds=10.0,
        daemon_dial=DaemonDialConfig(mode="ssh_forward", port=18780, control_token="tok"),
    )
    task = asyncio.create_task(
        ensure_ssh_forward(
            handle=handle,
            profile=prof_slow,
            token="tok",
            daemon_lock=dlock,
            ssh_forward_procs=procs,
            daemon_caps_by_machine=caps_map,
        )
    )
    for _ in range(50):
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
            break
        await asyncio.sleep(0.02)
    assert pid_file.exists()
    pgid_cancel = int(pid_file.read_text(encoding="utf-8").strip())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "m_ssh_to" not in procs
    await _assert_pgid_gone(pgid_cancel)


@pytest.mark.asyncio
async def test_dual_mode_envd_pty_tracking_wait_transport_timeout_and_persisted_ro_gates() -> None:
    """P1-1, P2-7, P2-9, P3-1: capability gates, restart recovery via fresh runtime & PTY bounds."""
    from dataclasses import replace as dc_replace

    from kaly.worker.machine_rpc import LocalMachineCommandDispatcher

    descs = _sample_descriptors()
    # Add a connection backend with transfer=None to verify opensol_connection_config override
    descs["no_transfer_conn"] = {
        "name": "no_transfer_conn",
        "capabilities": {"sandboxes": "none", "connection": "forbidden", "processes": "none"},
        "sandbox_manager": None,
        "connection": {"exec": True, "shell": True, "transfer": None},
        "process_manager": None,
    }
    fake = _FakeOpenSolModule(descs)
    vm_prof = MachineBackendProfile(
        profile_id="vm-dual-pty",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_prof}, opensol_module=fake
    )
    runtime_after_restart = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_prof}, opensol_module=fake
    )
    try:
        # 1. Immutable-point fork without archive transfer projects snapshot_fidelity='none'
        proj_no_arch = project_machine_capabilities(
            {
                "backend_name": "hypothetical_vm",
                "sandbox_manager": {
                    "sandbox": {
                        "stop": {"preserves_memory": True},
                        "fork": {"preserves_memory": True, "supports_immutable_point": True},
                    }
                },
                "connection": {"transfer": None},
            },
            profile=MachineBackendProfile(
                profile_id="hyp",
                backend="hypothetical_vm",
                ownership_mode="managed",
                daemon_dial=DaemonDialConfig(mode="none"),
            ),
            local_workspace_managed=False,
        )
        assert proj_no_arch.fork_fidelity == "memory_and_fs"
        assert proj_no_arch.snapshot_fidelity == "none"

        # 2. P1-1: dial.enable_files=False blocks BOTH daemon files AND O4 opensol_transfer;
        #    dial.enable_oar=False intersects with live remote daemon oar.enabled=True!
        proj_disabled_daemon = project_machine_capabilities(
            {"backend_name": "remote", "connection": {"transfer": {"file": True, "archive": True}}},
            profile=MachineBackendProfile(
                profile_id="rem-nofiles-nooar",
                backend="remote",
                ownership_mode="managed",
                daemon_dial=DaemonDialConfig(
                    mode="direct_http",
                    endpoint_template="http://127.0.0.1:8780",
                    enable_files=False,
                    enable_oar=False,
                ),
            ),
            daemon_caps={"files": {"enabled": True, "mode": "rw"}, "oar": {"enabled": True}},
        )
        assert proj_disabled_daemon.files.enabled is False
        assert proj_disabled_daemon.files.via == "none"
        assert proj_disabled_daemon.daemon.supports_oar is False

        # P1-1: Runtime O4 transfer_read_file & transfer_write_file obey dial.enable_files=False!
        vm_no_files_prof = MachineBackendProfile(
            profile_id="vm-no-files",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            daemon_dial=DaemonDialConfig(mode="none", enable_files=False),
        )
        h_nf = await runtime.create(
            MachineCreateSpec(
                machine_id="m_o4_disabled",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
                profile=vm_no_files_prof,
            )
        )
        assert h_nf.capabilities is not None
        assert h_nf.capabilities.files.enabled is False
        assert h_nf.capabilities.files.via == "none"
        with pytest.raises(MachineUnsupportedError):
            await runtime.transfer_read_file(h_nf, "a.txt")
        with pytest.raises(MachineUnsupportedError):
            await runtime.transfer_write_file(h_nf, "a.txt", b"blocked")

        # P1-1: opensol_connection_config override with transfer=None disables O4 transfer!
        vm_conn_override = MachineBackendProfile(
            profile_id="vm-conn-no-transfer",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_connection_config={"backend": "no_transfer_conn", "config": {}},
            daemon_dial=DaemonDialConfig(mode="none", enable_files=True),
        )
        h_conn_ov = await runtime.create(
            MachineCreateSpec(
                machine_id="m_conn_override",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
                profile=vm_conn_override,
            )
        )
        assert h_conn_ov.capabilities is not None
        assert h_conn_ov.capabilities.files.enabled is False
        with pytest.raises(MachineUnsupportedError):
            await runtime.transfer_read_file(
                dc_replace(h_conn_ov, capabilities=None), "x.txt"
            )

        # 3. P2-7: LocalMachineCommandDispatcher._intersect_persisted_files_caps & persisted gates
        h_ro = await runtime.create(
            MachineCreateSpec(
                machine_id="m_persisted_ro",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        assert h_ro.capabilities is not None
        h_ro_persisted = dc_replace(
            h_ro,
            capabilities=dc_replace(
                h_ro.capabilities,
                files=dc_replace(h_ro.capabilities.files, mode="ro"),
            ),
        )
        intersected_ro = LocalMachineCommandDispatcher._intersect_persisted_files_caps(
            h_ro.capabilities, h_ro_persisted
        )
        assert intersected_ro.files.enabled is True
        assert intersected_ro.files.mode == "ro"
        h_off_persisted_src = dc_replace(
            h_ro,
            capabilities=dc_replace(
                h_ro.capabilities,
                files=dc_replace(h_ro.capabilities.files, enabled=False, mode="none", via="none"),
            ),
        )
        intersected_off = LocalMachineCommandDispatcher._intersect_persisted_files_caps(
            h_ro.capabilities, h_off_persisted_src
        )
        assert intersected_off.files.enabled is False
        assert intersected_off.files.via == "none"

        # Simulate Worker restart cleanly using a FRESH OpenSolMachineRuntime sharing `fake`!
        h_ro_persisted = dc_replace(h_ro, capabilities=intersected_ro)
        with pytest.raises(PermissionError):
            await runtime_after_restart.transfer_write_file(h_ro_persisted, "blocked.txt", b"no")
        h_off_persisted = dc_replace(h_ro, capabilities=intersected_off)
        with pytest.raises(MachineUnsupportedError):
            await runtime_after_restart.transfer_read_file(h_off_persisted, "blocked.txt")
        with pytest.raises(MachineUnsupportedError):
            await runtime_after_restart.transfer_write_file(h_off_persisted, "blocked.txt", b"no")

        # 4. P1-11, P2-9, P3-1: Dual-mode (envd) pty=True & pty=False enforcement + restart recovery
        #    via fresh runtime + terminal cleanup + bounded PTY cache (zero private-dict access!)
        h = await runtime.create(
            MachineCreateSpec(
                machine_id="m_dual_pty",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        p_pty = await runtime.process_operation(
            h, action="spawn", params={"cmd": ["sh"], "pty": True, "cols": 80, "rows": 24}
        )
        p_pipe = await runtime.process_operation(
            h, action="spawn", params={"cmd": ["cat"], "pty": False, "stdin": True}
        )
        pid_pty = p_pty["process_id"]
        pid_pipe = p_pipe["process_id"]
        assert runtime.process_pty_cache_size == 2

        # Omitting pty routes each PID with its true tracked pty flag (fake enforces ref.pty!)
        await runtime.process_operation(
            h, action="input", params={"process_id": pid_pty, "data": "pty-in\n"}
        )
        await runtime.process_operation(
            h,
            action="input",
            params={"process_id": pid_pipe, "data": "pipe-in\n", "close": True},
        )

        # Fresh runtime (simulating Worker restart with empty cache) recovers true pty via pm.list!
        assert runtime_after_restart.process_pty_cache_size == 0
        await runtime_after_restart.process_operation(
            h, action="input", params={"process_id": pid_pipe, "data": "recovered\n"}
        )
        assert runtime_after_restart.process_pty_cache_size == 2

        # Explicit pty mismatch rejected by dual-mode fake; explicit matching pty succeeds
        with pytest.raises(MachineConfigError):
            await runtime.process_operation(
                h, action="input", params={"process_id": pid_pipe, "data": "x", "pty": True}
            )
        await runtime.process_operation(
            h, action="input", params={"process_id": pid_pipe, "data": "ok", "pty": False}
        )

        # wait(timeout=None) must NOT swallow transport TimeoutError as timed_out=True!
        fake.wait_error = _FakeTimeoutError("transport timeout")
        with pytest.raises(MachineUnavailableError):
            await runtime.process_operation(h, action="wait", params={"process_id": pid_pipe})
        fake.wait_error = None

        # Terminal wait() and terminal inspect() prune PTY cache, and pm.list() never re-inserts
        # completed processes!
        wait_done = await runtime.process_operation(
            h, action="wait", params={"process_id": pid_pipe}
        )
        assert wait_done["timed_out"] is False
        assert runtime.process_pty_cache_size == 1

        fake.inspect_state_by_pid = {pid_pty: "completed", pid_pipe: "completed"}  # type: ignore[attr-defined]
        insp_done = await runtime.process_operation(
            h, action="inspect", params={"process_id": pid_pty}
        )
        assert insp_done["state"] == "completed"
        assert runtime.process_pty_cache_size == 0
        # Calling list() when both processes are completed keeps cache size at 0!
        listed = await runtime.process_operation(h, action="list", params={})
        assert len(listed["processes"]) == 2
        assert runtime.process_pty_cache_size == 0

        # P3-1: PTY cache is strictly bounded at 4096 entries
        for i in range(4150):
            runtime.record_process_pty("m_cap_test", f"pid_{i}", (i % 2 == 0))
        assert runtime.process_pty_cache_size == 4096
    finally:
        await runtime.aclose()
        await runtime_after_restart.aclose()


@pytest.mark.asyncio
async def test_daemon_client_tls_reverse_h2_ssl_fast_fail_and_attached_probe_mapping() -> None:
    """P2-4 & P3-2: TLS CA guards, permanent SSLError fast-fail, attached probe 503 mapping."""
    from kaly.machine.daemon_client import MachineDaemonClient
    from kaly.transport.reverse_h2 import ReverseH2TunnelClient, TunnelContext, TunnelDialConfig

    # 1. P2-4: MachineDaemonClient ignores invalid tls_ca on http://, fails cleanly on https://
    http_ep = ControlEndpoint(
        control_url="http://127.0.0.1:8780",
        control_token="tok",
        dial_mode="direct_http",
        tls_ca="NOT-A-VALID-PEM",
    )
    async with MachineDaemonClient(http_ep):
        pass

    for bad_ca in ("NOT-A-VALID-PEM", "非ASCII证书内容"):
        https_ep = ControlEndpoint(
            control_url="https://127.0.0.1:8780",
            control_token="tok",
            dial_mode="direct_http",
            tls_ca=bad_ca,
        )
        with pytest.raises(MachineUnavailableError) as exc_info:
            MachineDaemonClient(https_ep)
        assert exc_info.value.code == "daemon_tls_error"

    # 2. P2-4: ReverseH2TunnelClient fails fast on permanent ssl.SSLError (WRONG_VERSION_NUMBER)
    #    instead of retrying for reconnect_grace_seconds!
    async def _plaintext_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.read(64)
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_plaintext_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def _dummy_asgi(_scope: Any, _receive: Any, _send: Any) -> None:
        return None

    t_ctx = TunnelContext(
        tunnel_id="tun_ssl",
        namespace="ns1",
        resource_group_id="rg1",
        thread_id="th1",
        machine_id="mc1",
        turn_id="turn1",
        fencing_token=1,
    )
    h2 = ReverseH2TunnelClient(
        TunnelDialConfig(
            ws_url=f"wss://127.0.0.1:{port}/v1/tunnels/tun_ssl/stream",
            control_token="tok",
            reconnect_grace_seconds=5.0,
        ),
        asgi_app=_dummy_asgi,
        tunnel_context=t_ctx,
    )
    t0 = time.monotonic()
    try:
        with pytest.raises(ssl.SSLError):
            await h2.start()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Expected permanent ssl.SSLError fast-fail, took {elapsed:.2f}s"
    finally:
        await h2.aclose()
        server.close()
        await server.wait_closed()

    # 3. P1-5 & P3-2: Attached non-sandbox host NotFoundError in BOTH _open_connection AND
    #    conn.exec(["true"]) across create()/inspect()/keep_alive() -> 503 MachineUnavailableError!
    fake = _FakeOpenSolModule(_sample_descriptors())
    fake.open_connection_error_by_backend["ssh"] = _FakeNotFoundError("ssh host not found")
    ssh_prof = MachineBackendProfile(
        profile_id="ssh-att-probe",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "user@missing.example.invalid"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"ssh": ssh_prof}, opensol_module=fake)
    try:
        with pytest.raises(MachineUnavailableError) as att_exc:
            await runtime.create(
                MachineCreateSpec(
                    machine_id="m_att_probe_nf",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="ssh",
                    ownership_mode="attached",
                )
            )
        assert not isinstance(att_exc.value, MachineLostError)

        # Now let open_connection succeed, inject NotFoundError into conn.exec(["true"])!
        fake.open_connection_error_by_backend.clear()
        h_att = await runtime.create(
            MachineCreateSpec(
                machine_id="m_att_exec_nf",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="ssh",
                ownership_mode="attached",
            )
        )

        def _raise_nf(_call: dict[str, Any]) -> _FakeExecResult:
            raise _FakeNotFoundError("ssh binary or remote target disappeared")

        fake.exec_handler = _raise_nf
        with pytest.raises(MachineUnavailableError) as create_nf:
            await runtime.create(
                MachineCreateSpec(
                    machine_id="m_att_create_exec_nf",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="ssh",
                    ownership_mode="attached",
                )
            )
        assert not isinstance(create_nf.value, MachineLostError)

        with pytest.raises(MachineUnavailableError) as inspect_nf:
            await runtime.inspect(h_att)
        assert not isinstance(inspect_nf.value, MachineLostError)

        with pytest.raises(MachineUnavailableError) as ka_nf:
            await runtime.keep_alive(h_att)
        assert not isinstance(ka_nf.value, MachineLostError)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_terminate_process_group_outer_cancel_sigkill_and_permission_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: Outer cancellation cleanup completion, SIGKILL escalation on cancel, EPERM race."""
    from kaly.machine._opensol_daemon import terminate_process_group

    async def _assert_pgid_gone(pgid: int, *, max_wait_seconds: float = 1.5) -> None:
        deadline = time.monotonic() + max_wait_seconds
        while True:
            try:
                os.kill(-pgid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= deadline:
                pytest.fail(f"Process group -{pgid} still alive after {max_wait_seconds:.2f}s")
            await asyncio.sleep(0.01)

    # 1. Calling terminate_process_group() / aclose() inside an ALREADY-CANCELLED task's finally:
    #    with multiple active child processes & stderr_tasks MUST clean up ALL of them without
    #    spurious CancelledError re-raise!
    procs: list[asyncio.subprocess.Process] = []
    stderr_tasks: list[asyncio.Task[bytes]] = []
    for _ in range(2):
        p = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            "exec sleep 30",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert p.stderr is not None
        procs.append(p)
        stderr_tasks.append(asyncio.create_task(p.stderr.read()))

    cleaned_count = 0
    started_ev = asyncio.Event()

    async def _cancellable_owner() -> None:
        nonlocal cleaned_count
        try:
            started_ev.set()
            await asyncio.sleep(30)
        finally:
            for p, st in zip(procs, stderr_tasks, strict=True):
                await terminate_process_group(p, stderr_task=st)
                cleaned_count += 1

    owner_task = asyncio.create_task(_cancellable_owner())
    await started_ev.wait()
    owner_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner_task
    assert cleaned_count == 2
    for p in procs:
        await _assert_pgid_gone(p.pid)

    # 2. Cancelling DURING the grace wait on a SIGTERM-ignoring child MUST escalate to SIGKILL!
    ready_file = tmp_path / "trap_ready"
    stubborn = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        f"trap '' TERM; echo ok > '{ready_file}'; exec sleep 30",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(50):
        if ready_file.exists():
            break
        await asyncio.sleep(0.02)
    assert ready_file.exists()
    term_task = asyncio.create_task(terminate_process_group(stubborn, grace=5.0))
    await asyncio.sleep(0.15)
    term_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await term_task
    await _assert_pgid_gone(stubborn.pid)

    # 3. PermissionError -> ProcessLookupError race on proc.terminate()/proc.kill() does not raise
    class _FakeRacyProc:
        pid = 999_999
        returncode: int | None = None

        def terminate(self) -> None:
            raise ProcessLookupError("exited between killpg and terminate")

        def kill(self) -> None:
            raise ProcessLookupError("exited between killpg and kill")

        async def wait(self) -> int:
            await asyncio.sleep(5)
            return 0

    def _raise_eperm(_pid: int, _sig: int) -> None:
        raise PermissionError("not permitted")

    monkeypatch.setattr(os, "killpg", _raise_eperm)
    await terminate_process_group(_FakeRacyProc(), grace=0.05)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_eviction_fingerprints_boot_default_replacement_and_bind_isolation() -> None:
    """P1-2, P1-3, P2-8: behavioral eviction & bind_machine_profile isolation (no private dicts)."""
    from kaly.machine.opensol_runtime import _credential_fingerprint

    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_e2b = MachineBackendProfile(
        profile_id="boot-e2b",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-v1"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"e2b": boot_e2b}, opensol_module=fake)
    try:
        # 1. P2-8: register_profile(boot_v2, default_for_backend=False) updates default_for_backend
        #    for profile_id=None creates/inspects!
        boot_e2b_v2 = MachineBackendProfile(
            profile_id="boot-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "boot-v2"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(boot_e2b_v2, default_for_backend=False, boot_registered=False)
        h_def = await runtime.create(
            MachineCreateSpec(
                machine_id="m_boot_def_v2",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
                profile=None,
            )
        )
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "boot-v2"})

        # 2. P1-2(a): Shared/default profile (shared-e2b, comp-key) vs unrelated machine bound to
        #    (shared-e2b, other-key): evict_credentials(profile_id, fp_comp) evicts comp-key from
        #    BOTH shared & default caches while keeping unrelated m_other (other-key) intact!
        shared_comp = MachineBackendProfile(
            profile_id="shared-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "comp-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(shared_comp, default_for_backend=True, boot_registered=False)
        other_same_id = MachineBackendProfile(
            profile_id="shared-e2b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "other-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_other = await runtime.create(
            MachineCreateSpec(
                machine_id="m_other_same_id",
                namespace="ns_other",
                resource_group_id="rg_other",
                backend_type="e2b",
                profile=other_same_id,
            )
        )
        runtime.evict_credentials(
            profile_id="shared-e2b",
            credential_fingerprint=_credential_fingerprint(shared_comp),
        )
        # m_other still inspects using its cached "other-key" (zero new backend creations!)
        creations_before = len(fake.backend_creations)
        await runtime.inspect(h_other)
        assert len(fake.backend_creations) == creations_before
        # Revoked "comp-key" MUST NOT be reused for a fresh default create (profile=None)!
        h_after_comp = await runtime.create(
            MachineCreateSpec(
                machine_id="m_after_comp_evict",
                namespace="ns2",
                resource_group_id="rg2",
                backend_type="e2b",
                profile=None,
            )
        )
        assert fake.backend_creations[-1][1].get("api_key") != "comp-key"
        await runtime.destroy(h_after_comp)

        # 3. P1-2(b): Boot default replaced by non-boot default -> BOTH evict_credentials(pid) AND
        #    evict_all(preserve_gc_profiles=False) MUST evict the non-boot default!
        non_boot_def1 = MachineBackendProfile(
            profile_id="non-boot-def-1",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "non-boot-def-key-1"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(non_boot_def1, default_for_backend=True, boot_registered=False)
        runtime.evict_credentials(profile_id="non-boot-def-1")
        h_nb1 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_after_nb1",
                namespace="ns2",
                resource_group_id="rg2",
                backend_type="e2b",
                profile=None,
            )
        )
        assert fake.backend_creations[-1][1].get("api_key") != "non-boot-def-key-1"
        await runtime.destroy(h_nb1)

        non_boot_def2 = MachineBackendProfile(
            profile_id="non-boot-def-2",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "non-boot-def-key-2"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(non_boot_def2, default_for_backend=True, boot_registered=False)
        runtime.evict_all(preserve_gc_profiles=False)
        h_nb2 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_after_nb2",
                namespace="ns2",
                resource_group_id="rg2",
                backend_type="e2b",
                profile=None,
            )
        )
        assert fake.backend_creations[-1][1].get("api_key") != "non-boot-def-key-2"
        await runtime.destroy(h_nb2)

        # 4. P1-3: bind_machine_profile() on m1 MUST preserve sibling m2 & shared/default profile,
        #    while evicting an orphaned private pool entry when m_priv is rebound!
        shared_p13 = MachineBackendProfile(
            profile_id="shared-p13",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "shared-p13-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(shared_p13, default_for_backend=True, boot_registered=False)
        h_m1 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_p13_1",
                namespace="ns3",
                resource_group_id="rg3",
                backend_type="e2b",
                profile=shared_p13,
            )
        )
        h_m2 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_p13_2",
                namespace="ns3",
                resource_group_id="rg3",
                backend_type="e2b",
                profile=shared_p13,
            )
        )
        custom_p13 = MachineBackendProfile(
            profile_id="custom-p13",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "custom-p13-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.bind_machine_profile(
            "m_p13_1", custom_p13, namespace="ns3", resource_group_id="rg3"
        )
        # m2 MUST remain pooled & inspectable with ZERO new backend creations!
        c_before_m2 = len(fake.backend_creations)
        await runtime.inspect(h_m2)
        assert len(fake.backend_creations) == c_before_m2
        # shared_p13 MUST still be default for fresh creates!
        h_m3 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_p13_3",
                namespace="ns3",
                resource_group_id="rg3",
                backend_type="e2b",
                profile=None,
            )
        )
        assert len(fake.backend_creations) == c_before_m2  # reused pooled shared-p13!

        # Rebinding a privately-bound machine (unused elsewhere) evicts its orphaned pool entry!
        priv_old = MachineBackendProfile(
            profile_id="priv-p13-old",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "priv-old-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_priv = await runtime.create(
            MachineCreateSpec(
                machine_id="m_p13_priv",
                namespace="ns3",
                resource_group_id="rg3",
                backend_type="e2b",
                profile=priv_old,
            )
        )
        pool_with_priv = runtime.pool_size
        runtime.bind_machine_profile(
            h_priv.machine_id, custom_p13, namespace="ns3", resource_group_id="rg3"
        )
        assert runtime.pool_size == pool_with_priv - 1

        for hh in (h_def, h_other, h_m1, h_m2, h_m3, h_priv):
            await runtime.destroy(hh)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_fork_snapshot_explicit_profile_daemon_dial_rotation_tls_and_sentinels(
    tmp_path: Path,
) -> None:
    """P2-4, P2-5, P2-6, P2-8, P3-1, P3-5: fork/snapshot pool cleanup, dial rotation,
    daemon_tls_error propagation, restarted machine_daemon dispatcher, live connection transfer
    override, _UNSET capability sentinel, and vanished PID pruning!
    """
    import threading
    from dataclasses import replace as dc_replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from kaly.gateway.errors import GatewayHTTPError
    from kaly.machine._opensol_daemon import format_endpoint_template
    from kaly.machine.daemon_client import MachineDaemonClient
    from kaly.worker.machine_rpc import LocalMachineCommandDispatcher, _map_domain_error

    descs = _sample_descriptors()
    # Add sub-backends that return None / {} for connection and process_manager (P3-5!)
    descs["null_conn_sub"] = {
        "name": "null_conn_sub",
        "capabilities": {"sandboxes": "none", "connection": "none", "processes": "none"},
        "sandbox_manager": None,
        "connection": None,
        "process_manager": None,
    }
    fake = _FakeOpenSolModule(descs)

    daemon_state: dict[str, Any] = {"reset_fail": False, "written": []}

    class _LoopbackDaemonHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path_only = self.path.split("?", 1)[0]
            if path_only == "/v1/capabilities":
                self._send_json(
                    200,
                    {
                        "app_name": "kapy-daemon",
                        "tunnel": {"enabled": True},
                        "files": {"enabled": True, "mode": "rw"},
                        "oar": {"enabled": True},
                    },
                )
            elif path_only == "/v1/state":
                self._send_json(200, {"active_tunnels": 0, "active_oar_sessions": 0})
            elif path_only == "/v1/files/read":
                raw = b"daemon-ro-ok"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Kaly-File-Size", str(len(raw)))
                self.send_header("X-Kaly-Truncated", "false")
                self.end_headers()
                self.wfile.write(raw)
            else:
                self._send_json(404, {"code": "not_found", "message": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(n) if n else b""
            path_only = self.path.split("?", 1)[0]
            if path_only == "/v1/reset-ephemeral":
                if daemon_state["reset_fail"]:
                    self._send_json(500, {"code": "reset_boom", "message": "reset fail"})
                else:
                    self._send_json(200, {"tunnels_cleared": 0, "oar_sessions_terminated": 0})
            else:
                self._send_json(404, {"code": "not_found", "message": "not found"})

        def do_PUT(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            path_only = self.path.split("?", 1)[0]
            if path_only == "/v1/files/write":
                daemon_state["written"].append(body)
                self._send_json(200, {"path": "a.txt", "written_bytes": len(body)})
            else:
                self._send_json(404, {"code": "not_found", "message": "not found"})

    daemon_srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackDaemonHandler)
    daemon_port = daemon_srv.server_address[1]
    daemon_thread = threading.Thread(target=daemon_srv.serve_forever, daemon=True)
    daemon_thread.start()
    daemon_url = f"http://127.0.0.1:{daemon_port}"

    art_store = LocalFsArtifactStore(data_dir=tmp_path / "art_r6")
    vm_default = MachineBackendProfile(
        profile_id="vm-default",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        opensol_config={"api_key": "vm-def-key"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=daemon_url,
            control_token="tok-v1",
            enable_files=True,
            files_mode="rw",
        ),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_default},
        opensol_module=fake,
        artifact_store=art_store,
    )
    runtime_restart = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_default},
        opensol_module=fake,
        artifact_store=art_store,
    )
    try:
        # 1. P3-1 & P2-6: case-insensitive / stripped HTTPS:// + daemon_tls_error end-to-end!
        assert (
            format_endpoint_template(
                DaemonDialConfig(mode="direct_http"),
                MachineHandle(
                    machine_id="m_fmt",
                    backend_type="custom_cloud_vm",
                    namespace="ns1",
                    resource_group_id="rg1",
                    connection_endpoint="  HTTPS://127.0.0.1:8780/ ",
                ),
            )
            == "HTTPS://127.0.0.1:8780"
        )
        with pytest.raises(MachineUnavailableError) as tls_upper:
            MachineDaemonClient(
                ControlEndpoint(
                    control_url="  HTTPS://127.0.0.1:8780/  ",
                    control_token="tok",
                    dial_mode="direct_http",
                    tls_ca="NOT-A-VALID-PEM",
                )
            )
        assert tls_upper.value.code == "daemon_tls_error"

        bad_tls_prof = MachineBackendProfile(
            profile_id="vm-bad-tls",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_config={"api_key": "vm-tls-key"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template="HTTPS://127.0.0.1:8780",
                control_token="tok",
                tls_ca="NOT-A-VALID-PEM",
            ),
        )
        # Separate runtime without custom_http_client so MachineDaemonClient constructs SSLContext!
        tls_runtime = OpenSolMachineRuntime(
            profiles={"custom_cloud_vm": bad_tls_prof}, opensol_module=fake
        )
        try:
            h_tls = await tls_runtime.create(
                MachineCreateSpec(
                    machine_id="m_tls_prop",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="custom_cloud_vm",
                )
            )
            with pytest.raises(MachineUnavailableError) as ep_tls_err:
                await tls_runtime.get_control_endpoint(h_tls)
            assert ep_tls_err.value.code == "daemon_tls_error"
            mapped_gw = _map_domain_error(ep_tls_err.value)
            assert mapped_gw.status_code == 503
            assert mapped_gw.code == "daemon_tls_error"
        finally:
            await tls_runtime.aclose()

        # 2. P2-5: daemon_dial rotation via bind_machine_profile() AND register_profile() clears
        #    cached daemon caps immediately (even when opensol_config is identical)!
        h_dial = await runtime.create(
            MachineCreateSpec(
                machine_id="m_dial_rot",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        await runtime.get_control_endpoint(h_dial)
        caps_with_daemon = runtime.capabilities("custom_cloud_vm", machine_id=h_dial.machine_id)
        assert caps_with_daemon.daemon.enabled is True
        assert caps_with_daemon.files.via == "machine_daemon"

        # Projecting with dial.mode="none" MUST project daemon.enabled=False even with daemon_caps!
        proj_none = project_machine_capabilities(
            {"backend_name": "custom_cloud_vm", "connection": {"transfer": None}},
            profile=MachineBackendProfile(
                profile_id="none-dial",
                backend="custom_cloud_vm",
                ownership_mode="managed",
                daemon_dial=DaemonDialConfig(mode="none"),
            ),
            daemon_caps={"files": {"enabled": True, "mode": "rw"}, "oar": {"enabled": True}},
        )
        assert proj_none.daemon.enabled is False
        assert proj_none.files.via == "none"

        # Rotate daemon_dial to mode="none" via register_profile() with SAME opensol_config!
        vm_default_nodial = MachineBackendProfile(
            profile_id="vm-default",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_config={"api_key": "vm-def-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        runtime.register_profile(vm_default_nodial, default_for_backend=True, boot_registered=False)
        caps_after_reg = runtime.capabilities("custom_cloud_vm", machine_id=h_dial.machine_id)
        assert caps_after_reg.daemon.enabled is False

        # Re-enable via bind_machine_profile(), probe, then switch back to mode="none" via bind!
        runtime.bind_machine_profile(h_dial.machine_id, vm_default)
        await runtime.get_control_endpoint(h_dial)
        assert runtime.capabilities("custom_cloud_vm", machine_id=h_dial.machine_id).daemon.enabled
        runtime.bind_machine_profile(h_dial.machine_id, vm_default_nodial)
        assert not runtime.capabilities(
            "custom_cloud_vm", machine_id=h_dial.machine_id
        ).daemon.enabled

        # Restore vm_default for remaining tests
        runtime.register_profile(vm_default, default_for_backend=True, boot_registered=False)

        # 3. P2-4: fork_machine(profile=explicit) on an UNBOUND handle uses explicit creds (never
        #    leaking default pool), cleans up child binding & pool even when compensating destroy()
        #    raises, and create_snapshot() cleans up pool for BOTH profile=ephem AND profile=None!
        fake.sandboxes[("e2b", "sbx_unbound_e2b")] = {"state": "running"}
        unbound_e2b_src = MachineHandle(
            machine_id="m_unbound_e2b_src",
            backend_type="e2b",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="managed",
            sandbox_id="sbx_unbound_e2b",
        )
        explicit_fork_prof = MachineBackendProfile(
            profile_id="explicit-fork-prof",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "explicit-fork-key"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template=daemon_url,
                control_token="tok-fork",
            ),
        )
        runtime.evict_all(preserve_gc_profiles=False)
        assert runtime.pool_size == 0
        creations_before_fork = len(fake.backend_creations)
        fork_res = await runtime.fork_machine(
            unbound_e2b_src,
            target_machine_id="m_fork_ok",
            target_resource_group_id="rg1",
            target_namespace="ns1",
            fidelity="memory_and_fs",
            profile=explicit_fork_prof,
        )
        assert fork_res.actual_fidelity == "memory_and_fs"
        assert len(fake.backend_creations) == creations_before_fork + 1
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "explicit-fork-key"})
        assert runtime.pool_size == 1  # ONLY explicit-fork-prof (no default pool leak!)
        await runtime.destroy(fork_res.handle)
        assert runtime.pool_size == 0

        # Failed fork_machine where reset_ephemeral fails AND compensating destroy() ALSO fails:
        # target_machine_id binding & orphaned pool entry MUST still be cleaned up!
        daemon_state["reset_fail"] = True
        next_fork_sid = f"e2b_fork_{fake._next_id + 1}"
        fake.destroy_error_by_sid[next_fork_sid] = [_FakeTransportError("transient delete fail")]
        with pytest.raises(MachineUnavailableError):
            await runtime.fork_machine(
                unbound_e2b_src,
                target_machine_id="m_fork_double_fail",
                target_resource_group_id="rg1",
                target_namespace="ns1",
                fidelity="memory_and_fs",
                profile=explicit_fork_prof,
            )
        daemon_state["reset_fail"] = False
        assert runtime.pool_size == 0

        # create_snapshot() on unbound handle cleans pool for BOTH profile=ephem & profile=None!
        fake.sandboxes[("custom_cloud_vm", "sbx_unbound_src")] = {"state": "running"}
        fake.files_by_sandbox[("custom_cloud_vm", "sbx_unbound_src")] = {
            "/workspace/hello.txt": b"hi"
        }
        unbound_src = MachineHandle(
            machine_id="m_unbound_src",
            backend_type="custom_cloud_vm",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="managed",
            sandbox_id="sbx_unbound_src",
        )
        ephem_snap_prof = MachineBackendProfile(
            profile_id="ephem-snap-prof",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_config={"api_key": "ephem-snap-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        await runtime.create_snapshot(unbound_src, profile=ephem_snap_prof)
        assert runtime.pool_size == 0
        # Register a non-registered fallback (no default) -> profile=None creates <backend>-default
        # pool entry, which create_snapshot()'s unconditional finally MUST evict!
        snap_rt = OpenSolMachineRuntime(opensol_module=fake, artifact_store=art_store)
        try:
            await snap_rt.create_snapshot(unbound_src, profile=None)
            assert snap_rt.pool_size == 0
        finally:
            await snap_rt.aclose()

        # 4. P2-8: LocalMachineCommandDispatcher end-to-end restarted machine_daemon ro/disabled
        #    enforcement via _resolve_files_channel(), plus live connection.capabilities() check!
        reg_restart = MachineBackendRegistry(opensol_runtime=runtime_restart)
        ka_restart = KeepAwakeManager()
        dispatcher = LocalMachineCommandDispatcher(
            registry=reg_restart,
            keep_awake_manager=ka_restart,
        )
        try:
            h_dm = await runtime.create(
                MachineCreateSpec(
                    machine_id="m_dm_restart",
                    namespace="ns1",
                    resource_group_id="rg1",
                    backend_type="custom_cloud_vm",
                )
            )
            assert h_dm.capabilities is not None
            h_dm_ro = dc_replace(
                h_dm,
                capabilities=dc_replace(
                    h_dm.capabilities,
                    files=dc_replace(
                        h_dm.capabilities.files, enabled=True, mode="ro", via="machine_daemon"
                    ),
                ),
            )
            read_ok = await dispatcher.read_file(
                machine_id=h_dm_ro.machine_id,
                machine_ref=h_dm_ro.to_machine_ref(),
                backend_type="custom_cloud_vm",
                path="a.txt",
            )
            assert read_ok["content"] == "daemon-ro-ok"
            with pytest.raises(GatewayHTTPError) as ro_err:
                await dispatcher.write_file(
                    machine_id=h_dm_ro.machine_id,
                    machine_ref=h_dm_ro.to_machine_ref(),
                    backend_type="custom_cloud_vm",
                    path="a.txt",
                    content="blocked",
                )
            assert ro_err.value.status_code == 403
            assert not daemon_state["written"]

            h_dm_off = dc_replace(
                h_dm,
                capabilities=dc_replace(
                    h_dm.capabilities,
                    files=dc_replace(
                        h_dm.capabilities.files, enabled=False, mode=None, via="none"
                    ),
                ),
            )
            with pytest.raises(GatewayHTTPError) as off_read_err:
                await dispatcher.read_file(
                    machine_id=h_dm_off.machine_id,
                    machine_ref=h_dm_off.to_machine_ref(),
                    backend_type="custom_cloud_vm",
                    path="a.txt",
                )
            assert off_read_err.value.status_code == 400
            with pytest.raises(GatewayHTTPError) as off_write_err:
                await dispatcher.write_file(
                    machine_id=h_dm_off.machine_id,
                    machine_ref=h_dm_off.to_machine_ref(),
                    backend_type="custom_cloud_vm",
                    path="a.txt",
                    content="blocked",
                )
            assert off_write_err.value.status_code == 400
        finally:
            await ka_restart.aclose()

        # P2-8: Live lease.connection.capabilities() returning transfer=None rejects O4 transfer
        # even when static lease.capabilities.files.enabled is True!
        h_live_o4 = await runtime.create(
            MachineCreateSpec(
                machine_id="m_live_conn_cap",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
                profile=vm_default_nodial,
            )
        )
        assert h_live_o4.capabilities is not None and h_live_o4.capabilities.files.enabled is True
        fake.live_connection_caps_override = {"exec": True, "shell": True, "transfer": None}
        try:
            with pytest.raises(MachineUnsupportedError):
                await runtime.transfer_read_file(h_live_o4, "a.txt")
        finally:
            fake.live_connection_caps_override = None

        # 5. P3-5: Explicit _UNSET sentinel prevents null/empty sub-backend override from falling
        #    back to primary backend's connection or process_manager capabilities!
        null_sub_prof = MachineBackendProfile(
            profile_id="vm-null-sub",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_connection_config={"backend": "null_conn_sub", "config": {}},
            opensol_process_manager_config={"backend": "null_conn_sub", "config": {}},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        null_sub_caps = runtime.capabilities("custom_cloud_vm", profile=null_sub_prof)
        assert null_sub_caps.files.enabled is False
        assert null_sub_caps.snapshot_fidelity == "none"
        assert null_sub_caps.processes == {"enabled": False}

        # 6. P3-5: Vanished PIDs absent from unfiltered pm.list() are pruned from PTY cache!
        h_van = await runtime.create(
            MachineCreateSpec(
                machine_id="m_vanished_pid",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
                profile=vm_default_nodial,
            )
        )
        p1 = await runtime.process_operation(
            h_van, action="spawn", params={"cmd": ["sh"], "pty": True}
        )
        p2 = await runtime.process_operation(
            h_van, action="spawn", params={"cmd": ["cat"], "pty": False, "stdin": True}
        )
        pid1 = p1["process_id"]
        pid2 = p2["process_id"]
        # Simulate pid1 vanishing completely from OS / pm.list() (not even listed as completed!)
        getattr(fake, "expected_pty_by_pid", {}).pop(pid1, None)
        await runtime.process_operation(h_van, action="list", params={})
        assert runtime.process_pty_cache_size == 1
        # Simulate OS PID reuse: pid1 now re-appears with pty=False; input routes cleanly!
        getattr(fake, "expected_pty_by_pid", {})[pid1] = False
        await runtime.process_operation(
            h_van, action="input", params={"process_id": pid1, "data": "reused\n"}
        )
        assert runtime.process_pty_cache_size == 2
        await runtime.process_operation(h_van, action="kill", params={"process_id": pid1})
        await runtime.process_operation(h_van, action="kill", params={"process_id": pid2})
    finally:
        await runtime.aclose()
        await runtime_restart.aclose()
        daemon_srv.shutdown()
        daemon_srv.server_close()


@pytest.mark.asyncio
async def test_r7_boot_dial_pool_rotation_pty_race_whitespace_and_aclose(
    tmp_path: Path,
) -> None:
    """P1-1, P2-1, P2-2, P2-5, P3-1:
    - Boot-profile matching covers full ``daemon_dial`` and non-boot ``register_profile()``
      demotes previously boot-registered IDs instead of promoting them.
    - Active sibling pools sharing ``profile_id`` survive pool creation; ``profile_id``-only
      rebinds evict orphaned pool keys; ``daemon_dial`` rotation between two ``direct_http``
      configs re-probes ``/v1/capabilities`` and restarts live ``ssh_forward`` on mismatch.
    - Concurrent ``pm.list()`` + ``pm.spawn()`` preserves newly spawned PID PTY hints on ``envd``.
    - Whitespace/blank URL handling fails closed across ``tunnel_stream_ws_url``,
      ``format_endpoint_template``, and ``opensol_expose``.
    - ``terminate_process_group()`` closes transport on grace-wait cancel and ``aclose()``
      finishes remaining teardown even on mid-loop cancellation.
    """
    import signal
    import stat
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from kaly.machine._opensol_daemon import (
        format_endpoint_template,
        terminate_process_group,
    )

    daemon_state: dict[str, Any] = {
        "caps_hits": 0,
        "auth_headers": [],
        "caps_body": {
            "app_name": "kapy-daemon",
            "tunnel": {"enabled": True},
            "files": {"enabled": True, "mode": "rw"},
            "oar": {"enabled": True},
        },
    }

    class _MutableDaemonHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path_only = self.path.split("?", 1)[0]
            if path_only == "/v1/capabilities":
                daemon_state["caps_hits"] += 1
                daemon_state["auth_headers"].append(self.headers.get("Authorization"))
                self._send_json(200, daemon_state["caps_body"])
            else:
                self._send_json(404, {"code": "not_found", "message": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MutableDaemonHandler)
    srv_port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    daemon_url = f"http://127.0.0.1:{srv_port}"

    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_e2b = MachineBackendProfile(
        profile_id="e2b-boot",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rt_boot = OpenSolMachineRuntime(profiles={"e2b": boot_e2b}, opensol_module=fake)
    try:
        # 1. P1-1(a): Tenant machine with SAME boot profile_id & opensol_config but a tenant
        #    daemon_dial secret MUST NOT match boot profile -> evicted by namespace & evict_all!
        tenant_dial_prof = MachineBackendProfile(
            profile_id="e2b-boot",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "boot-key"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template=daemon_url,
                control_token="tenant-secret-tok",
            ),
        )
        h_tenant = await rt_boot.create(
            MachineCreateSpec(
                machine_id="m_tenant_dial",
                namespace="ns_tenant",
                resource_group_id="rg_tenant",
                backend_type="e2b",
                profile=tenant_dial_prof,
            )
        )
        ep_t1 = await rt_boot.get_control_endpoint(h_tenant)
        assert ep_t1.control_token == "tenant-secret-tok"
        assert rt_boot.capabilities("e2b", machine_id=h_tenant.machine_id).daemon.enabled is True

        # Namespace revocation MUST evict tenant daemon_dial binding (falls back to boot mode=none)
        rt_boot.evict_credentials(namespace="ns_tenant")
        assert rt_boot.capabilities("e2b", machine_id=h_tenant.machine_id).daemon.enabled is False
        with pytest.raises(MachineConfigError):
            await rt_boot.get_control_endpoint(h_tenant)

        # Re-bind tenant daemon_dial, probe, then evict_all() MUST ALSO evict it!
        rt_boot.bind_machine_profile(
            h_tenant.machine_id,
            tenant_dial_prof,
            namespace="ns_tenant",
            resource_group_id="rg_tenant",
        )
        ep_t2 = await rt_boot.get_control_endpoint(h_tenant)
        assert ep_t2.control_token == "tenant-secret-tok"
        rt_boot.evict_all()
        assert rt_boot.capabilities("e2b", machine_id=h_tenant.machine_id).daemon.enabled is False

        # 2. P1-1(b): Non-boot register_profile() reusing boot profile_id demotes boot status
        #    so subsequent evict_all() evicts the non-boot credential set!
        non_boot_rot = MachineBackendProfile(
            profile_id="e2b-boot",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "non-boot-rotated-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        rt_boot.register_profile(non_boot_rot, default_for_backend=True, boot_registered=False)
        await rt_boot.create(
            MachineCreateSpec(
                machine_id="m_non_boot_check",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "non-boot-rotated-key"})
        rt_boot.evict_all()
        await rt_boot.create(
            MachineCreateSpec(
                machine_id="m_after_demoted_evict",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )
        # Evicted non-boot replacement MUST NOT survive as e2b default!
        assert fake.backend_creations[-1] == ("e2b", {})
    finally:
        await rt_boot.aclose()

    # 3. P2-1: Active sibling pool preservation, profile_id-only rebind eviction, and
    #    discriminating two-direct_http daemon_dial rotation + live ssh_forward restart!
    vm_def_v1 = MachineBackendProfile(
        profile_id="vm-shared",
        backend="custom_cloud_vm",
        ownership_mode="managed",
        opensol_config={"api_key": "vm-same-key"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=daemon_url,
            control_token="tok-v1",
            enable_files=True,
            files_mode="rw",
        ),
    )
    rt_pool = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": vm_def_v1},
        opensol_module=fake,
    )
    try:
        # (a) Two concurrent tenants sharing profile_id="e2b-profile" with distinct keys keep BOTH
        #     entries cached in pool (pool_size == 2, zero redundant creations on inspect)!
        sib1_prof = MachineBackendProfile(
            profile_id="e2b-profile",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "sib-key-1"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        sib2_prof = MachineBackendProfile(
            profile_id="e2b-profile",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "sib-key-2"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_sib1 = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_sib_1",
                namespace="ns_s1",
                resource_group_id="rg_s1",
                backend_type="e2b",
                profile=sib1_prof,
            )
        )
        h_sib2 = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_sib_2",
                namespace="ns_s2",
                resource_group_id="rg_s2",
                backend_type="e2b",
                profile=sib2_prof,
            )
        )
        assert rt_pool.pool_size == 2
        creations_sib = len(fake.backend_creations)
        await rt_pool.inspect(h_sib1)
        await rt_pool.inspect(h_sib2)
        assert len(fake.backend_creations) == creations_sib

        # (b) profile_id-only rebind (identical opensol_config) evicts the old orphaned pool key!
        pid_a = MachineBackendProfile(
            profile_id="pid-only-a",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "identical-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        pid_b = MachineBackendProfile(
            profile_id="pid-only-b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "identical-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_pid = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_pid_rebind",
                namespace="ns_p",
                resource_group_id="rg_p",
                backend_type="e2b",
                profile=pid_a,
            )
        )
        assert rt_pool.pool_size == 3
        rt_pool.bind_machine_profile(h_pid.machine_id, pid_b, namespace="ns_p")
        assert rt_pool.pool_size == 2  # orphaned ("pid-only-a", fp) evicted immediately!
        await rt_pool.inspect(h_pid)
        assert rt_pool.pool_size == 3  # populated ("pid-only-b", fp)

        # (c) Two-direct_http daemon_dial rotation via register_profile() AND bind_machine_profile()
        #     re-probes /v1/capabilities and updates projected capabilities (for BOTH bound and
        #     unbound shared-default handles)!
        daemon_state["caps_hits"] = 0
        daemon_state["auth_headers"].clear()
        h_rot = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_dial_two_http",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="custom_cloud_vm",
            )
        )
        h_unbound_def = MachineHandle(
            machine_id="m_unbound_def_dial",
            backend_type="custom_cloud_vm",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="managed",
            sandbox_id=h_rot.sandbox_id,
        )
        await rt_pool.get_control_endpoint(h_rot)
        await rt_pool.get_control_endpoint(h_unbound_def)
        assert daemon_state["caps_hits"] == 2
        assert daemon_state["auth_headers"][-2:] == ["Bearer tok-v1", "Bearer tok-v1"]
        assert (
            rt_pool.capabilities("custom_cloud_vm", machine_id=h_rot.machine_id).files.mode == "rw"
        )
        assert rt_pool.capabilities(
            "custom_cloud_vm", machine_id=h_rot.machine_id
        ).daemon.supports_oar

        # Mutate loopback daemon response & rotate via register_profile() (same opensol_config!)
        daemon_state["caps_body"] = {
            "app_name": "kapy-daemon",
            "tunnel": {"enabled": True},
            "files": {"enabled": True, "mode": "ro"},
            "oar": {"enabled": False},
        }
        vm_def_v2 = MachineBackendProfile(
            profile_id="vm-shared",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_config={"api_key": "vm-same-key"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template=daemon_url,
                control_token="tok-v2",
                enable_files=True,
                files_mode="rw",
            ),
        )
        rt_pool.register_profile(vm_def_v2, default_for_backend=True, boot_registered=False)
        await rt_pool.get_control_endpoint(h_rot)
        await rt_pool.get_control_endpoint(h_unbound_def)
        assert daemon_state["caps_hits"] == 4
        assert daemon_state["auth_headers"][-2:] == ["Bearer tok-v2", "Bearer tok-v2"]
        c_rot_v2 = rt_pool.capabilities("custom_cloud_vm", machine_id=h_rot.machine_id)
        assert c_rot_v2.files.mode == "ro"
        assert c_rot_v2.daemon.supports_oar is False
        c_unb_v2 = rt_pool.capabilities("custom_cloud_vm", machine_id=h_unbound_def.machine_id)
        assert c_unb_v2.files.mode == "ro"
        assert c_unb_v2.daemon.supports_oar is False

        # Mutate back & rotate via bind_machine_profile() -> re-probes with tok-v3!
        daemon_state["caps_body"] = {
            "app_name": "kapy-daemon",
            "tunnel": {"enabled": True},
            "files": {"enabled": True, "mode": "rw"},
            "oar": {"enabled": True},
        }
        vm_def_v3 = MachineBackendProfile(
            profile_id="vm-shared",
            backend="custom_cloud_vm",
            ownership_mode="managed",
            opensol_config={"api_key": "vm-same-key"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template=daemon_url,
                control_token="tok-v3",
                enable_files=True,
                files_mode="rw",
            ),
        )
        rt_pool.bind_machine_profile(h_rot.machine_id, vm_def_v3, namespace="ns1")
        await rt_pool.get_control_endpoint(h_rot)
        assert daemon_state["caps_hits"] == 5
        assert daemon_state["auth_headers"][-1] == "Bearer tok-v3"
        assert (
            rt_pool.capabilities("custom_cloud_vm", machine_id=h_rot.machine_id).files.mode == "rw"
        )

        # (d) Live ssh_forward dial rotation restarts the forwarder process cleanly!
        pid_log = tmp_path / "fake_ssh_pids.log"
        fake_ssh_script = tmp_path / "fake_ssh_fwd.py"
        fake_ssh_script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "spec = sys.argv[sys.argv.index('-L') + 1]\n"
            "local_port = int(spec.split(':')[1])\n"
            f"with open({str(pid_log)!r}, 'a') as f: f.write(f'{{os.getpid()}}\\n')\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        if self.path == '/healthz':\n"
            "            body = b'{\"status\":\"ok\"}'\n"
            "        else:\n"
            "            body = json.dumps({'tunnel': {'enabled': True}, "
            "'files': {'enabled': True, 'mode': 'rw'}, "
            "'oar': {'enabled': False}}).encode()\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "HTTPServer(('127.0.0.1', local_port), H).serve_forever()\n"
        )
        fake_ssh_script.chmod(fake_ssh_script.stat().st_mode | stat.S_IEXEC)
        ssh_prof_v1 = MachineBackendProfile(
            profile_id="ssh-fwd-rot",
            backend="ssh",
            ownership_mode="attached",
            opensol_config={"destination": "user@host1", "program": str(fake_ssh_script)},
            daemon_dial=DaemonDialConfig(
                mode="ssh_forward", ssh_host="host1", control_token="ssh-tok-1"
            ),
        )
        ssh_prof_v2 = MachineBackendProfile(
            profile_id="ssh-fwd-rot",
            backend="ssh",
            ownership_mode="attached",
            opensol_config={"destination": "user@host1", "program": str(fake_ssh_script)},
            daemon_dial=DaemonDialConfig(
                mode="ssh_forward", ssh_host="host1", control_token="ssh-tok-2"
            ),
        )
        h_ssh_fwd = MachineHandle(
            machine_id="m_ssh_fwd_rot",
            backend_type="ssh",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="attached",
        )
        rt_pool.bind_machine_profile(h_ssh_fwd.machine_id, ssh_prof_v1)
        ep_fwd1 = await rt_pool.get_control_endpoint(h_ssh_fwd)
        assert ep_fwd1.control_token == "ssh-tok-1"
        pids_after_1 = [int(x) for x in pid_log.read_text().splitlines() if x.strip()]
        assert len(pids_after_1) == 1

        # Rotating control_token MUST restart ssh_forward with a fresh PID & new token!
        rt_pool.bind_machine_profile(h_ssh_fwd.machine_id, ssh_prof_v2)
        ep_fwd2 = await rt_pool.get_control_endpoint(h_ssh_fwd)
        assert ep_fwd2.control_token == "ssh-tok-2"
        pids_after_2 = [int(x) for x in pid_log.read_text().splitlines() if x.strip()]
        assert len(pids_after_2) == 2
        assert pids_after_2[0] != pids_after_2[1]

        # 4. P2-2: Concurrent pm.list() + pm.spawn() preserves newly spawned PID PTY hint on envd!
        envd_like_prof = MachineBackendProfile(
            profile_id="envd-race-prof",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "envd-race-key"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_race = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_pty_race",
                namespace="ns_race",
                resource_group_id="rg_race",
                backend_type="e2b",
                profile=envd_like_prof,
            )
        )
        # Seed one existing PID so pm.list() returns a pre-spawn snapshot without new_pid
        p_old = await rt_pool.process_operation(
            h_race, action="spawn", params={"cmd": ["sh"], "pty": False, "stdin": True}
        )
        old_pid = p_old["process_id"]

        list_entered = asyncio.Event()
        release_list = asyncio.Event()

        # Inject an envd-style delayed pm.list() (returns pty=None, snapshots BEFORE spawn!)
        async def _delayed_envd_list() -> list[Any]:
            snap = [
                _FakeProcessInfo(
                    process=_FakeProcessRef("e2b", old_pid, pty=None),
                    state="running",
                    native_state="running",
                    outcome=None,
                )
            ]
            list_entered.set()
            await release_list.wait()
            return snap

        fake.pm_list_hook = _delayed_envd_list  # type: ignore[attr-defined]
        try:
            list_task = asyncio.create_task(
                rt_pool.process_operation(h_race, action="list", params={})
            )
            await asyncio.wait_for(list_entered.wait(), timeout=2.0)
            # Concurrent spawn completes WHILE pm.list() is in flight!
            p_new = await rt_pool.process_operation(
                h_race, action="spawn", params={"cmd": ["sh"], "pty": True}
            )
            new_pid = p_new["process_id"]
            assert p_new["pty"] is True
            release_list.set()
            await list_task
            # Immediately send input WITHOUT explicit pty -> MUST use preserved pty=True hint!
            # (Also clear pm_list_hook to None or keep returning pty=None like envd so fallback
            #  cannot recover pty=True if prune_process_pty wrongly deleted it!)
            fake.pm_list_hook = lambda: asyncio.sleep(0, result=[])  # type: ignore[attr-defined]
            inp_res = await rt_pool.process_operation(
                h_race, action="input", params={"process_id": new_pid, "data": "echo hi\n"}
            )
            assert inp_res["written"] == len("echo hi\n")
        finally:
            fake.pm_list_hook = None  # type: ignore[attr-defined]

        # 5. P2-5: Whitespace stripping & blank-input fail-closed parity across all 3 URL helpers!
        ws_ok = ControlEndpoint(
            control_url="  HTTPS://127.0.0.1:8780/prefix/  ",
            control_token="tok",
            dial_mode="direct_http",
        ).tunnel_stream_ws_url("tun_abc")
        assert ws_ok == "wss://127.0.0.1:8780/prefix/v1/tunnels/tun_abc/stream"
        for bad_ctrl_url in ("   ", "http://", "https://   "):
            with pytest.raises(MachineConfigError):
                ControlEndpoint(
                    control_url=bad_ctrl_url, control_token="tok", dial_mode="direct_http"
                ).tunnel_stream_ws_url("tun_abc")

        h_ws = MachineHandle(
            machine_id="m_ws",
            backend_type="custom_cloud_vm",
            namespace="ns1",
            resource_group_id="rg1",
            connection_endpoint="  10.0.0.5  ",
        )
        assert (
            format_endpoint_template(DaemonDialConfig(mode="direct_http"), h_ws)
            == "http://10.0.0.5:8780"
        )
        for bad_dial, bad_ep in [
            (DaemonDialConfig(mode="direct_http", endpoint_template="   "), "10.0.0.5"),
            (DaemonDialConfig(mode="direct_http", endpoint_template="{sandbox_id}"), "10.0.0.5"),
            (DaemonDialConfig(mode="direct_http"), "   "),
        ]:
            h_bad = MachineHandle(
                machine_id="m_ws_bad",
                backend_type="custom_cloud_vm",
                namespace="ns1",
                resource_group_id="rg1",
                connection_endpoint=bad_ep,
            )
            with pytest.raises(MachineConfigError):
                format_endpoint_template(bad_dial, h_bad)

        # opensol_expose strips whitespace & rejects blank exposed.url!
        exp_prof = MachineBackendProfile(
            profile_id="exp-ws-prof",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "exp-ws-key"},
            daemon_dial=DaemonDialConfig(mode="opensol_expose", control_token="exp-tok"),
        )
        h_exp = await rt_pool.create(
            MachineCreateSpec(
                machine_id="m_exp_ws",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
                profile=exp_prof,
            )
        )
        fake.expose_handler = lambda _sid, _port: _FakeExposedEndpoint(url=f"  {daemon_url}/  ")
        try:
            ep_exp = await rt_pool.get_control_endpoint(h_exp)
            assert ep_exp.control_url == daemon_url
        finally:
            fake.expose_handler = None

        fake.expose_handler = lambda _sid, _port: _FakeExposedEndpoint(url="   ")
        try:
            with pytest.raises(MachineUnavailableError):
                await rt_pool.get_control_endpoint(h_exp)
        finally:
            fake.expose_handler = None

        # 6. P3-1: terminate_process_group closes transport on CancelledError during grace wait,
        #    and OpenSolMachineRuntime.aclose() still tears down remaining forwarders on mid-loop
        #    cancellation!
        closed_transports: list[bool] = []
        killed_pids: list[int] = []

        class _FakeTransport:
            def close(self) -> None:
                closed_transports.append(True)

        class _StubbornFakeProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.returncode: int | None = None
                self._transport = _FakeTransport()

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                killed_pids.append(self.pid)

            async def wait(self) -> int:
                await asyncio.sleep(60)
                return 0

        fake_proc = _StubbornFakeProc(999991)
        orig_killpg = os.killpg

        def _fake_killpg(pgid: int, sig: int) -> None:
            if pgid == 999991:
                if sig == signal.SIGKILL:
                    killed_pids.append(pgid)
                return
            orig_killpg(pgid, sig)

        os.killpg = _fake_killpg  # type: ignore[assignment]
        try:
            t_cancel = asyncio.create_task(
                terminate_process_group(fake_proc, grace=10.0)  # type: ignore[arg-type]
            )
            await asyncio.sleep(0.02)
            t_cancel.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_cancel
            assert 999991 in killed_pids
            assert closed_transports == [True]
        finally:
            os.killpg = orig_killpg  # type: ignore[assignment]

        # Mid-loop cancellation during aclose() with 2 live SIGTERM-ignoring ssh_forwarders MUST
        # still kill BOTH forwarder processes and close the HTTP client before re-raising!
        stubborn_pid_log = tmp_path / "stubborn_aclose_pids.log"
        stubborn_ssh = tmp_path / "stubborn_ssh_fwd.py"
        stubborn_ssh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, signal, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "spec = sys.argv[sys.argv.index('-L') + 1]\n"
            "local_port = int(spec.split(':')[1])\n"
            f"with open({str(stubborn_pid_log)!r}, 'a') as f: f.write(f'{{os.getpid()}}\\n')\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        body = b'{\"status\":\"ok\"}' if self.path == '/healthz' else "
            "json.dumps({'tunnel':{'enabled':True},'files':{'enabled':False},'oar':{'enabled':False}}).encode()\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "HTTPServer(('127.0.0.1', local_port), H).serve_forever()\n"
        )
        stubborn_ssh.chmod(stubborn_ssh.stat().st_mode | stat.S_IEXEC)
        rt_aclose = OpenSolMachineRuntime(opensol_module=fake)
        stub_prof = MachineBackendProfile(
            profile_id="ssh-stub-aclose",
            backend="ssh",
            ownership_mode="attached",
            opensol_config={"destination": "u@h", "program": str(stubborn_ssh)},
            daemon_dial=DaemonDialConfig(mode="ssh_forward", ssh_host="h", control_token="t"),
        )
        for mid in ("m_aclose_1", "m_aclose_2"):
            h_ac = MachineHandle(
                machine_id=mid,
                backend_type="ssh",
                namespace="ns1",
                resource_group_id="rg1",
                ownership_mode="attached",
            )
            rt_aclose.bind_machine_profile(mid, stub_prof)
            await rt_aclose.get_control_endpoint(h_ac)
        stub_pids = [int(x) for x in stubborn_pid_log.read_text().splitlines() if x.strip()]
        assert len(stub_pids) == 2

        aclose_task = asyncio.create_task(rt_aclose.aclose())
        await asyncio.sleep(0.05)
        aclose_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await aclose_task
        # Give OS a moment to reap SIGKILLed children; BOTH PIDs must be dead!
        deadline_reap = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < deadline_reap:
            alive = []
            for spid in stub_pids:
                try:
                    os.kill(spid, 0)
                    alive.append(spid)
                except ProcessLookupError:
                    pass
            if not alive:
                break
            await asyncio.sleep(0.05)
        for spid in stub_pids:
            with pytest.raises(ProcessLookupError):
                os.kill(spid, 0)
    finally:
        await rt_pool.aclose()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_boot_profile_sandbox_spec_eviction_and_daemon_caps_fingerprinting(
    tmp_path: Path,
) -> None:
    """P1-1 & P2-1: Full boot profile fingerprinting & remote daemon caps cache invalidation."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    # 1. P1-1: Tenant profile sharing boot profile_id/opensol_config/daemon_dial BUT carrying
    #    secret-bearing default_sandbox_spec MUST be evicted by BOTH scoped evict_credentials()
    #    AND unscoped evict_all() (falling back to the clean boot profile without tenant secret)!
    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_prof = MachineBackendProfile(
        profile_id="boot-archive-box",
        backend="archive_box",
        ownership_mode="managed",
        opensol_config={"api_key": "shared-boot-key"},
        default_sandbox_spec={"env": {"BOOT_ONLY": "1"}},
        max_keep_awake_seconds=3600,
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    tenant_secret_prof = MachineBackendProfile(
        profile_id="boot-archive-box",
        backend="archive_box",
        ownership_mode="managed",
        opensol_config={"api_key": "shared-boot-key"},
        default_sandbox_spec={"env": {"BOOT_ONLY": "1", "TENANT_SECRET": "top-secret-xyz"}},
        max_keep_awake_seconds=3600,
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rt = OpenSolMachineRuntime(profiles={"archive_box": boot_prof}, opensol_module=fake)
    try:
        # Scoped eviction drops the tenant binding carrying ONLY a different default_sandbox_spec
        h_sec_1 = await rt.create(
            MachineCreateSpec(
                machine_id="m_tenant_sec_1",
                namespace="ns_sec",
                resource_group_id="rg_sec",
                backend_type="archive_box",
                profile=tenant_secret_prof,
            )
        )
        assert fake.created_specs[-1]["env"]["TENANT_SECRET"] == "top-secret-xyz"
        # Before eviction, Path B fork_machine() resolves the bound tenant profile with secret
        await rt.fork_machine(
            h_sec_1,
            target_machine_id="m_tenant_sec_1_fork_pre",
            target_namespace="ns_sec",
            target_resource_group_id="rg_sec",
            fidelity="filesystem_only",
        )
        assert fake.created_specs[-1]["env"]["TENANT_SECRET"] == "top-secret-xyz"

        rt.evict_credentials(namespace="ns_sec")
        await rt.fork_machine(
            h_sec_1,
            target_machine_id="m_tenant_sec_1_fork_post",
            target_namespace="ns_sec",
            target_resource_group_id="rg_sec",
            fidelity="filesystem_only",
        )
        assert "TENANT_SECRET" not in fake.created_specs[-1]["env"]
        assert fake.created_specs[-1]["env"]["BOOT_ONLY"] == "1"

        # Unscoped evict_all() ALSO evicts the tenant binding & preserves the clean boot profile
        h_sec_2 = await rt.create(
            MachineCreateSpec(
                machine_id="m_tenant_sec_2",
                namespace="ns_sec2",
                resource_group_id="rg_sec2",
                backend_type="archive_box",
                profile=tenant_secret_prof,
            )
        )
        assert fake.created_specs[-1]["env"]["TENANT_SECRET"] == "top-secret-xyz"

        rt.evict_all()
        await rt.fork_machine(
            h_sec_2,
            target_machine_id="m_tenant_sec_2_fork_post",
            target_namespace="ns_sec2",
            target_resource_group_id="rg_sec2",
            fidelity="filesystem_only",
        )
        assert "TENANT_SECRET" not in fake.created_specs[-1]["env"]
        assert fake.created_specs[-1]["env"]["BOOT_ONLY"] == "1"
    finally:
        await rt.aclose()

    # 2. P2-1: Loopback HTTP daemon enforcing Bearer token (200 on good-tok, 401 otherwise)
    auth_state: dict[str, Any] = {"valid_token": "good-tok", "hits": 0}

    class _AuthCapsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            if self.path != "/v1/capabilities":
                self.send_response(404)
                self.end_headers()
                return
            auth_state["hits"] += 1
            expected = f"Bearer {auth_state['valid_token']}"
            if self.headers.get("Authorization") != expected:
                body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(
                {
                    "app_name": "kapy-daemon",
                    "tunnel": {"enabled": True},
                    "files": {"enabled": True, "mode": "ro"},
                    "oar": {"enabled": False},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _AuthCapsHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    daemon_url = f"http://127.0.0.1:{port}"

    good_prof = MachineBackendProfile(
        profile_id="vm-auth-shared",
        backend="custom_cloud_vm",
        ownership_mode="attached",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=daemon_url,
            control_token="good-tok",
            enable_files=True,
            files_mode="rw",
        ),
    )
    bad_prof = MachineBackendProfile(
        profile_id="vm-auth-shared",
        backend="custom_cloud_vm",
        ownership_mode="attached",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=daemon_url,
            control_token="bad-tok",
            enable_files=True,
            files_mode="rw",
        ),
    )
    rt_auth = OpenSolMachineRuntime(
        profiles={"custom_cloud_vm": good_prof}, opensol_module=fake
    )
    h_unbound = MachineHandle(
        machine_id="m_shared_auth_unbound",
        backend_type="custom_cloud_vm",
        namespace="ns_auth",
        resource_group_id="rg_auth",
        ownership_mode="attached",
    )
    try:
        # Initial probe succeeds & caches live daemon caps (files.mode='ro')
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 1
        assert (
            rt_auth.capabilities("custom_cloud_vm", machine_id=h_unbound.machine_id).files.mode
            == "ro"
        )
        # Repeat with identical endpoint hits cache (no extra HTTP call)
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 1

        # (a) Explicit rotated profile= bypasses stale cache via endpoint fingerprint -> 401!
        with pytest.raises(MachineUnavailableError):
            await rt_auth.get_control_endpoint(h_unbound, profile=bad_prof)
        assert auth_state["hits"] == 2

        # (b) evict_all() clears cached caps for unbound shared/default handles:
        #     First re-register the SAME good_prof (identical endpoint fingerprint) to prove
        #     evict_all() itself forced a fresh /v1/capabilities probe, then verify bad_prof -> 401!
        rt_auth.evict_all()
        rt_auth.register_profile(good_prof, default_for_backend=True, boot_registered=False)
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 3

        rt_auth.evict_all()
        rt_auth.register_profile(bad_prof, default_for_backend=True, boot_registered=False)
        with pytest.raises(MachineUnavailableError):
            await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 4

        # Restore good_prof, cache again, then test scoped evict_credentials (profile_id,
        # machine_ids, namespace) all force a fresh /v1/capabilities handshake!
        rt_auth.register_profile(good_prof, default_for_backend=True, boot_registered=False)
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 5

        rt_auth.evict_credentials(profile_id="vm-auth-shared")
        rt_auth.register_profile(good_prof, default_for_backend=True, boot_registered=False)
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 6

        rt_auth.evict_credentials(machine_ids=(h_unbound.machine_id,))
        await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 7

        rt_auth.evict_credentials(namespace="ns_auth")
        # Server rotates required token -> must re-probe and fail 401!
        auth_state["valid_token"] = "rotated-on-server"
        with pytest.raises(MachineUnavailableError):
            await rt_auth.get_control_endpoint(h_unbound)
        assert auth_state["hits"] == 8
    finally:
        await rt_auth.aclose()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_reused_local_uds_and_ssh_forward_restore_live_daemon_caps_after_eviction(
    tmp_path: Path,
) -> None:
    """P2-2: Reuse fast path restores live restricted daemon caps after cache invalidation."""
    import stat
    import sys

    descs = _sample_descriptors()
    descs["local"] = {
        **descs["ssh"],
        "backend": "local",
        "connection": {**descs["ssh"]["connection"], "transfer": None},
    }
    fake = _FakeOpenSolModule(descs)
    ssh_pid_log = tmp_path / "p2_2_ssh_pids.log"
    fake_ssh = tmp_path / "p2_2_fake_ssh.py"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "spec = sys.argv[sys.argv.index('-L') + 1]\n"
        "local_port = int(spec.split(':')[1])\n"
        f"with open({str(ssh_pid_log)!r}, 'a') as f: f.write(f'{{os.getpid()}}\\n')\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = b'{\"status\":\"ok\"}' if self.path == '/healthz' else "
        "json.dumps({'tunnel':{'enabled':True},'files':{'enabled':True,'mode':'ro'},"
        "'oar':{'enabled':False}}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', local_port), H).serve_forever()\n"
    )
    fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IEXEC)

    # 2. local_uds reuse after evict_all() restores live files.enabled=False
    local_pid_log = tmp_path / "p2_2_local_pids.log"
    fake_local_daemon = tmp_path / "p2_2_fake_local_daemon.py"
    fake_local_daemon.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "listen = sys.argv[sys.argv.index('--control-listen') + 1]\n"
        "port = int(listen.rsplit(':', 1)[1])\n"
        f"with open({str(local_pid_log)!r}, 'a') as f: f.write(f'{{os.getpid()}}\\n')\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = b'{\"status\":\"ok\"}' if self.path == '/healthz' else "
        "json.dumps({'tunnel':{'enabled':True},'files':{'enabled':False,'mode':'none'},"
        "'oar':{'enabled':False}}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    fake_local_daemon.chmod(fake_local_daemon.stat().st_mode | stat.S_IEXEC)

    ssh_prof = MachineBackendProfile(
        profile_id="ssh-reuse-caps",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "u@h", "program": str(fake_ssh)},
        daemon_dial=DaemonDialConfig(
            mode="ssh_forward",
            ssh_host="h",
            control_token="ssh-reuse-tok",
            enable_files=True,
            files_mode="rw",
            enable_oar=True,
        ),
    )
    local_prof = MachineBackendProfile(
        profile_id="local-reuse-caps",
        backend="local",
        ownership_mode="managed",
        local_root=str(tmp_path / "local_machines"),
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            daemon_binary=str(fake_local_daemon),
            enable_files=True,
            files_mode="rw",
            enable_oar=True,
        ),
    )
    rt = OpenSolMachineRuntime(
        profiles={"ssh": ssh_prof, "local": local_prof}, opensol_module=fake
    )
    try:
        h_ssh = MachineHandle(
            machine_id="m_ssh_reuse_caps",
            backend_type="ssh",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="attached",
        )
        await rt.get_control_endpoint(h_ssh)
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "ro"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is False

        # Invalidate daemon caps cache via evict_all(): BEFORE re-dialing, capabilities() drops
        # back to optimistic profile defaults ('rw', oar=True); THEN get_control_endpoint() reuses
        # the SAME ssh_forward PID AND restores live restricted caps ('ro', oar=False)!
        rt.evict_all()
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "rw"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is True
        await rt.get_control_endpoint(h_ssh)
        ssh_pids = [int(x) for x in ssh_pid_log.read_text().splitlines() if x.strip()]
        assert len(ssh_pids) == 1
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "ro"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is False

        # Now test local_uds reuse fast path after evict_all()!
        h_local = await rt.create(
            MachineCreateSpec(
                machine_id="m_local_reuse_caps",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="local",
            )
        )
        await rt.get_control_endpoint(h_local)
        assert rt.capabilities("local", machine_id=h_local.machine_id).files.enabled is False
        assert rt.capabilities("local", machine_id=h_local.machine_id).daemon.supports_oar is False

        rt.evict_all()
        assert rt.capabilities("local", machine_id=h_local.machine_id).files.enabled is True
        assert rt.capabilities("local", machine_id=h_local.machine_id).daemon.supports_oar is True
        await rt.get_control_endpoint(h_local)
        local_pids = [int(x) for x in local_pid_log.read_text().splitlines() if x.strip()]
        assert len(local_pids) == 1
        assert rt.capabilities("local", machine_id=h_local.machine_id).files.enabled is False
        assert rt.capabilities("local", machine_id=h_local.machine_id).daemon.supports_oar is False
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_pty_hint_cache_concurrent_wait_kill_inspect_and_stale_list_races() -> None:
    """P2-5: Concurrent wait/kill/inspect & stale pm.list() never clobber or resurrect PIDs."""
    fake = _FakeOpenSolModule(_sample_descriptors())
    prof = MachineBackendProfile(
        profile_id="envd-p25",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rt = OpenSolMachineRuntime(profiles={"e2b": prof}, opensol_module=fake)
    try:
        h = await rt.create(
            MachineCreateSpec(
                machine_id="m_pty_p25",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )

        # (i) In-flight wait(), kill(), and terminal inspect() on a PID MUST NOT delete a newer
        #     concurrent spawn() that reused the same OS PID (both pty=True AND same-pty False)!
        for action_name in ("wait", "kill", "inspect"):
            for new_pty in (True, False):
                pid = f"reused_{action_name}_{'pty' if new_pty else 'pipe'}"
                fake.next_spawn_pid = pid
                await rt.process_operation(
                    h, action="spawn", params={"cmd": ["cat"], "pty": False, "stdin": True}
                )
                entered = asyncio.Event()
                release = asyncio.Event()

                async def _pause(
                    _pid: str,
                    *,
                    _entered: asyncio.Event = entered,
                    _release: asyncio.Event = release,
                    _action: str = action_name,
                ) -> Any:
                    _entered.set()
                    await _release.wait()
                    if _action == "inspect":
                        return _FakeProcessInfo(
                            process=_FakeProcessRef("e2b", _pid, pty=False),
                            state="completed",
                            native_state="completed",
                            outcome=_FakeProcessOutcome(exit=_FakeExitStatus(code=0, signal=None)),
                        )
                    return None

                if action_name == "wait":
                    fake.proc_wait_hook = _pause
                elif action_name == "kill":
                    fake.proc_kill_hook = _pause
                else:
                    fake.proc_inspect_hook = _pause

                try:
                    inflight = asyncio.create_task(
                        rt.process_operation(h, action=action_name, params={"process_id": pid})
                    )
                    await asyncio.wait_for(entered.wait(), timeout=2.0)

                    # Concurrent PID-reused spawn completes while old op is in flight!
                    fake.next_spawn_pid = pid
                    spawn_params: dict[str, Any] = (
                        {"cmd": ["sh"], "pty": True}
                        if new_pty
                        else {"cmd": ["cat"], "pty": False, "stdin": True}
                    )
                    p_reused = await rt.process_operation(
                        h, action="spawn", params=spawn_params
                    )
                    assert p_reused["process_id"] == pid
                    assert p_reused["pty"] is new_pty

                    release.set()
                    await inflight

                    # Hint MUST still be cached for the freshly spawned PID (including same-pty)!
                    assert rt.get_process_pty(h.machine_id, pid) is new_pty
                    assert rt.process_pty_cache_size == 1

                    # Disable pm.list fallback (like envd returning pty=None) and send input
                    # WITHOUT explicit pty: MUST use the preserved hint from the reused spawn!
                    fake.pm_list_hook = lambda: asyncio.sleep(0, result=[])  # type: ignore[attr-defined]
                    inp = await rt.process_operation(
                        h, action="input", params={"process_id": pid, "data": "ok\n"}
                    )
                    assert inp["written"] == 3
                finally:
                    fake.proc_wait_hook = None
                    fake.proc_kill_hook = None
                    fake.proc_inspect_hook = None
                    fake.pm_list_hook = None  # type: ignore[attr-defined]
                # Clean up this PID for the next scenario
                await rt.process_operation(h, action="kill", params={"process_id": pid})
                assert rt.process_pty_cache_size == 0

        # (ii) Stale in-flight pm.list() completing AFTER kill() MUST NOT resurrect the killed PID,
        #      and completing AFTER kill() + PID-reused spawn(pty=True) MUST NOT clobber pty=True!
        assert rt.process_pty_cache_size == 0
        fake.next_spawn_pid = "pid_stale_kill"
        await rt.process_operation(
            h, action="spawn", params={"cmd": ["cat"], "pty": False, "stdin": True}
        )
        list_entered = asyncio.Event()
        list_release = asyncio.Event()

        async def _stale_list_kill() -> list[Any]:
            list_entered.set()
            await list_release.wait()
            return [
                _FakeProcessInfo(
                    process=_FakeProcessRef("e2b", "pid_stale_kill", pty=False),
                    state="running",
                    native_state="running",
                    outcome=None,
                )
            ]

        fake.pm_list_hook = _stale_list_kill  # type: ignore[attr-defined]
        try:
            list_task = asyncio.create_task(rt.process_operation(h, action="list", params={}))
            await asyncio.wait_for(list_entered.wait(), timeout=2.0)
            await rt.process_operation(
                h, action="kill", params={"process_id": "pid_stale_kill"}
            )
            assert rt.process_pty_cache_size == 0
            list_release.set()
            await list_task
            assert rt.process_pty_cache_size == 0
        finally:
            fake.pm_list_hook = None  # type: ignore[attr-defined]

        # Stale pm.list() returning pty=False completing AFTER kill + reused spawn(pty=True)
        fake.next_spawn_pid = "pid_stale_reuse"
        await rt.process_operation(
            h, action="spawn", params={"cmd": ["cat"], "pty": False, "stdin": True}
        )
        list_entered2 = asyncio.Event()
        list_release2 = asyncio.Event()

        async def _stale_list_reuse() -> list[Any]:
            list_entered2.set()
            await list_release2.wait()
            return [
                _FakeProcessInfo(
                    process=_FakeProcessRef("e2b", "pid_stale_reuse", pty=False),
                    state="running",
                    native_state="running",
                    outcome=None,
                )
            ]

        fake.pm_list_hook = _stale_list_reuse  # type: ignore[attr-defined]
        try:
            list_task2 = asyncio.create_task(rt.process_operation(h, action="list", params={}))
            await asyncio.wait_for(list_entered2.wait(), timeout=2.0)
            await rt.process_operation(
                h, action="kill", params={"process_id": "pid_stale_reuse"}
            )
            fake.next_spawn_pid = "pid_stale_reuse"
            await rt.process_operation(
                h, action="spawn", params={"cmd": ["sh"], "pty": True}
            )
            list_release2.set()
            await list_task2
            # Must still send input with pty=True (not overwritten with stale pty=False!)
            fake.pm_list_hook = lambda: asyncio.sleep(0, result=[])  # type: ignore[attr-defined]
            inp2 = await rt.process_operation(
                h, action="input", params={"process_id": "pid_stale_reuse", "data": "hi\n"}
            )
            assert inp2["written"] == 3
        finally:
            fake.pm_list_hook = None  # type: ignore[attr-defined]
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_url_hostless_scheme_tunnel_id_guards_and_post_timeout_cancel_transport_close() -> (
    None
):
    """P2-6 & P3-2: Hostless/scheme/tunnel_id fail-closed guards & post-TimeoutError cancel."""
    import signal

    from kaly.machine._opensol_daemon import format_endpoint_template, terminate_process_group

    # 1. P2-6: format_endpoint_template() rejects missing hostname, non-HTTP schemes, and empty sub
    h_no_sbx = MachineHandle(
        machine_id="m_url_guard",
        backend_type="custom_cloud_vm",
        namespace="ns1",
        resource_group_id="rg1",
        sandbox_id=None,
        connection_endpoint="10.0.0.5",
    )
    for bad_tmpl in (
        "http://{sandbox_id}:{port}",
        "ftp://evil:8080",
        "ws://evil:8080",
        "http://:8780",
        "http://user@",
        "https://user:pass@:8780",
        "http://[::1",
        "[::1",
        "http://host.local:8780/\r\nX: 1",
        "http://host.local:8780/\r\n",
        "http://host.local:8780/ foo",
        "http://host.local:8780\x00",
        "http://host.local:8780/\x00",
        "http://host.local:8780/\x7f",
        "file:/etc/passwd",
        "mailto:user@example.com",
        "javascript:/foo",
        "http:/foo",
    ):
        with pytest.raises(MachineConfigError):
            format_endpoint_template(
                DaemonDialConfig(mode="direct_http", endpoint_template=bad_tmpl), h_no_sbx
            )

    # Also test connection_endpoint (endpoint_template=None) negatives and valid IPv6/port forms
    for bad_conn_ep in (
        "http://[::1",
        "[::1",
        "http://host.local:8780/\r\nX: 1",
        "http://host.local:8780/\r\n",
        "http://host.local:8780/ foo",
        "http://host.local:8780\x00",
        "http://host.local:8780/\x00",
        "http://host.local:8780/\x7f",
        "file:/etc/passwd",
        "mailto:user@example.com",
        "javascript:/foo",
        "ftp://evil:8080",
        "10.0.0.1:99999",
    ):
        h_bad_conn = MachineHandle(
            machine_id="m_url_bad_conn",
            backend_type="custom_cloud_vm",
            namespace="ns1",
            resource_group_id="rg1",
            connection_endpoint=bad_conn_ep,
        )
        with pytest.raises(MachineConfigError):
            format_endpoint_template(DaemonDialConfig(mode="direct_http"), h_bad_conn)

    for raw_conn, expected_url in (
        ("10.0.0.1:9000", "http://10.0.0.1:9000"),
        ("[::1]:9000", "http://[::1]:9000"),
        ("::1", "http://[::1]:8780"),
        ("[::1]", "http://[::1]:8780"),
        ("10.0.0.1", "http://10.0.0.1:8780"),
    ):
        h_ok_conn = MachineHandle(
            machine_id="m_url_ok_conn",
            backend_type="custom_cloud_vm",
            namespace="ns1",
            resource_group_id="rg1",
            connection_endpoint=raw_conn,
        )
        assert format_endpoint_template(DaemonDialConfig(mode="direct_http"), h_ok_conn) == (
            expected_url
        )

    # ControlEndpoint.tunnel_stream_ws_url() rejects hostless, malformed IPv6, CRLF/whitespace,
    # non-HTTP schemes, and traversal/whitespace/non-whitespace-control tunnel_ids
    for bad_url in (
        "http://:8780",
        "http://user@",
        "https://user:pass@",
        "http://[::1",
        "http://10.0.0.1:99999",
        "http://10.0.0.1:abc",
        "http://host.local:8780/\r\nX: 1",
        "http://host.local:8780/\r\n",
        "http://host.local:8780/ foo",
        "http://host.local:8780\x00",
        "file:/etc/passwd",
        "mailto:user@example.com",
    ):
        with pytest.raises(MachineConfigError):
            ControlEndpoint(
                control_url=bad_url, control_token="tok", dial_mode="direct_http"
            ).tunnel_stream_ws_url("tun_ok")

    valid_ep = ControlEndpoint(
        control_url="https://127.0.0.1:8780", control_token="tok", dial_mode="direct_http"
    )
    for bad_tid in (
        "",
        ".",
        "..",
        "a b",
        "tun/1",
        "tun\\1",
        "tun?x=1",
        "tun#frag",
        "tun\n1",
        "tun\x001",
        "tun\x7f1",
    ):
        with pytest.raises(MachineConfigError):
            valid_ep.tunnel_stream_ws_url(bad_tid)

    # 2. P3-2: Cancelling terminate_process_group() DURING the post-TimeoutError SIGKILL reap wait
    #    MUST still force-kill the process group AND close proc._transport before re-raising!
    closed_transports: list[bool] = []
    kill_signals: list[int] = []
    second_wait_entered = asyncio.Event()

    class _FakeTransport:
        def close(self) -> None:
            closed_transports.append(True)

    class _DoubleWaitProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode: int | None = None
            self._transport = _FakeTransport()
            self._wait_calls = 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            kill_signals.append(signal.SIGKILL)

        async def wait(self) -> int:
            self._wait_calls += 1
            if self._wait_calls == 2:
                second_wait_entered.set()
            await asyncio.sleep(60)
            return 0

    fake_proc = _DoubleWaitProc(999992)
    orig_killpg = os.killpg

    def _fake_killpg(pgid: int, sig: int) -> None:
        if pgid == 999992:
            kill_signals.append(sig)
            return
        orig_killpg(pgid, sig)

    os.killpg = _fake_killpg  # type: ignore[assignment]
    try:
        task = asyncio.create_task(
            terminate_process_group(fake_proc, grace=0.02)  # type: ignore[arg-type]
        )
        await asyncio.wait_for(second_wait_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert signal.SIGTERM in kill_signals
        assert signal.SIGKILL in kill_signals
        assert closed_transports == [True]
    finally:
        os.killpg = orig_killpg  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_pty_readonly_observations_never_defeat_eviction_and_tombstone_cap() -> None:
    """P2-1 & P3-3: Read-only list/inspect observations never defeat wait/kill/prune eviction,
    and forget_process_pty() tombstone cache enforces its 4096-entry LRU cap.
    """
    fake = _FakeOpenSolModule(_sample_descriptors())
    prof = MachineBackendProfile(
        profile_id="envd-p21",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "k"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    rt = OpenSolMachineRuntime(profiles={"e2b": prof}, opensol_module=fake)
    try:
        h = await rt.create(
            MachineCreateSpec(
                machine_id="m_pty_p21",
                namespace="ns1",
                resource_group_id="rg1",
                backend_type="e2b",
            )
        )

        # 1. Concurrent inspect() AND list() completing while wait() / kill() awaits the same PID
        #    MUST NOT bump mut_gen or prevent forget_process_pty() from evicting the exited PID
        #    (tested for BOTH pre-cached spawned PIDs AND uncached newly discovered PIDs)!
        for pre_seeded in (True, False):
            for term_action in ("wait", "kill"):
                for observer in ("inspect", "list"):
                    pid = f"obs_{'cached' if pre_seeded else 'uncached'}_{term_action}_{observer}"
                    if pre_seeded:
                        fake.next_spawn_pid = pid
                        await rt.process_operation(
                            h,
                            action="spawn",
                            params={"cmd": ["cat"], "pty": False, "stdin": True},
                        )
                        assert rt.get_process_pty(h.machine_id, pid) is False
                        assert rt.process_pty_cache_size == 1
                    else:
                        assert rt.get_process_pty(h.machine_id, pid) is None
                        assert rt.process_pty_cache_size == 0

                    entered = asyncio.Event()
                    release = asyncio.Event()

                    async def _hold_term(
                        _pid: str,
                        *,
                        _entered: asyncio.Event = entered,
                        _release: asyncio.Event = release,
                    ) -> None:
                        _entered.set()
                        await _release.wait()

                    if term_action == "wait":
                        fake.proc_wait_hook = _hold_term
                    else:
                        fake.proc_kill_hook = _hold_term

                    try:
                        if not pre_seeded:
                            # Keep pm.list() returning [] while wait/kill starts (simulating envd
                            # pty=None) so pid is strictly uncached when wait/kill snapshots gen!
                            fake.pm_list_hook = lambda: asyncio.sleep(0, result=[])  # type: ignore[attr-defined]
                        term_task = asyncio.create_task(
                            rt.process_operation(
                                h, action=term_action, params={"process_id": pid}
                            )
                        )
                        await asyncio.wait_for(entered.wait(), timeout=2.0)
                        if not pre_seeded:
                            assert rt.get_process_pty(h.machine_id, pid) is None
                            assert rt.process_pty_cache_size == 0

                        # Run concurrent read-only observer while wait()/kill() is in flight!
                        if observer == "inspect":
                            fake.proc_inspect_hook = lambda _p, _target=pid: _FakeProcessInfo(
                                process=_FakeProcessRef("e2b", _target, pty=False),
                                state="running",
                                native_state="running",
                                outcome=None,
                            )
                            await rt.process_operation(
                                h, action="inspect", params={"process_id": pid}
                            )
                        else:
                            fake.pm_list_hook = lambda _target=pid: asyncio.sleep(  # type: ignore[attr-defined]
                                0,
                                result=[
                                    _FakeProcessInfo(
                                        process=_FakeProcessRef("e2b", _target, pty=False),
                                        state="running",
                                        native_state="running",
                                        outcome=None,
                                    )
                                ],
                            )
                            await rt.process_operation(h, action="list", params={})

                        # Confirm observer discovered & cached ONLY pid before wait/kill finishes
                        assert rt.get_process_pty(h.machine_id, pid) is False
                        assert rt.process_pty_cache_size == 1

                        # Release wait()/kill() -> MUST still evict the PID cleanly!
                        release.set()
                        await term_task
                        assert rt.get_process_pty(h.machine_id, pid) is None
                        assert rt.process_pty_cache_size == 0
                    finally:
                        fake.proc_wait_hook = None
                        fake.proc_kill_hook = None
                        fake.proc_inspect_hook = None
                        fake.pm_list_hook = None  # type: ignore[attr-defined]

        # 2. Stale list() #1 returning [pid] committing right before fresher list() #2 returning []
        #    MUST allow list() #2's prune_process_pty() to evict pid cleanly!
        list1_entered = asyncio.Event()
        list1_release = asyncio.Event()
        list2_entered = asyncio.Event()
        list2_release = asyncio.Event()
        call_num = 0

        async def _two_lists() -> list[Any]:
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                list1_entered.set()
                await list1_release.wait()
                return [
                    _FakeProcessInfo(
                        process=_FakeProcessRef("e2b", "pid_l1_stale", pty=True),
                        state="running",
                        native_state="running",
                        outcome=None,
                    )
                ]
            list2_entered.set()
            await list2_release.wait()
            return []

        fake.pm_list_hook = _two_lists  # type: ignore[attr-defined]
        try:
            t_l1 = asyncio.create_task(rt.process_operation(h, action="list", params={}))
            await asyncio.wait_for(list1_entered.wait(), timeout=2.0)
            t_l2 = asyncio.create_task(rt.process_operation(h, action="list", params={}))
            await asyncio.wait_for(list2_entered.wait(), timeout=2.0)

            # Older list #1 commits first (newly discovers pid_l1_stale)
            list1_release.set()
            await t_l1
            assert rt.get_process_pty(h.machine_id, "pid_l1_stale") is True
            assert rt.process_pty_cache_size == 1

            # Fresher list #2 commits second with [] -> MUST prune pid_l1_stale!
            list2_release.set()
            await t_l2
            assert rt.get_process_pty(h.machine_id, "pid_l1_stale") is None
            assert rt.process_pty_cache_size == 0
        finally:
            fake.pm_list_hook = None  # type: ignore[attr-defined]

        # 3. P3-3: 4096 tombstone cap via public forget_process_pty() API (zero private dicts!)
        g0 = rt.snapshot_process_pty_gen()
        rt.forget_process_pty("m_tomb_cap", "pid_0")
        # Immediately after forget_process_pty, stale read-only record at g0 is blocked
        rt.record_process_pty("m_tomb_cap", "pid_0", True, if_not_modified_since_gen=g0)
        assert rt.get_process_pty("m_tomb_cap", "pid_0") is None

        # Push 4149 newer tombstones so pid_0 is evicted past the 4096 tombstone cap
        for i in range(1, 4150):
            rt.forget_process_pty("m_tomb_cap", f"pid_{i}")

        # pid_0 tombstone was evicted (so record at g0 succeeds), while pid_4149 is still active!
        rt.record_process_pty("m_tomb_cap", "pid_0", True, if_not_modified_since_gen=g0)
        assert rt.get_process_pty("m_tomb_cap", "pid_0") is True
        rt.record_process_pty("m_tomb_cap", "pid_4149", True, if_not_modified_since_gen=g0)
        assert rt.get_process_pty("m_tomb_cap", "pid_4149") is None
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_default_swap_adhoc_override_isolation_set_fingerprint_and_reprobe_cleanup(
    tmp_path: Path,
) -> None:
    """P2-2, P3-1, P3-2: Default-profile swap invalidation, ad-hoc profile=/dial_mode= isolation,
    canonical set/frozenset fingerprinting, and closed-port fast-path re-probe cleanup.
    """
    import stat
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from kaly.machine._opensol_daemon import (
        ManagedDaemon,
        ManagedSshForward,
        allocate_loopback_port,
        ensure_local_daemon,
        ensure_ssh_forward,
    )
    from kaly.machine.opensol_runtime import _boot_profile_fingerprint

    # 1. P3-2: Canonical deterministic set/frozenset normalization in _boot_profile_fingerprint
    p_set_a = MachineBackendProfile(
        profile_id="set-fp",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"tags": {"beta", "alpha", "gamma"}},
        default_sandbox_spec={"scopes": frozenset(["read", "write"])},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    p_set_b = MachineBackendProfile(
        profile_id="set-fp",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"tags": frozenset(["gamma", "alpha", "beta"])},
        default_sandbox_spec={"scopes": {"write", "read"}},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    p_set_diff = MachineBackendProfile(
        profile_id="set-fp",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"tags": {"beta", "alpha", "delta"}},
        default_sandbox_spec={"scopes": frozenset(["read", "write"])},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    assert _boot_profile_fingerprint(p_set_a) == _boot_profile_fingerprint(p_set_b)
    assert _boot_profile_fingerprint(p_set_a) != _boot_profile_fingerprint(p_set_diff)

    # 2. P2-2: Default-profile swap (identical daemon_dial, different SSH target/profile_id)
    #    invalidates unbound daemon caps, and ad-hoc profile=/dial_mode= overrides do not pollute!
    hits_a = 0
    hits_b = 0
    # Make _HandlerA's normal response strictly distinct from vm_normal's optimistic profile
    # defaults (files_mode='rw', enable_oar=True, app_name=None) so ad-hoc override non-pollution
    # and cross-profile 3-tuple matching are genuinely discriminated!
    handler_a_mode: dict[str, Any] = {"override": False}

    class _HandlerA(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            nonlocal hits_a
            hits_a += 1
            if handler_a_mode["override"]:
                payload = {
                    "app_name": "daemon-a-override",
                    "tunnel": {"enabled": True},
                    "files": {"enabled": False, "mode": "none"},
                    "oar": {"enabled": False},
                }
            else:
                payload = {
                    "app_name": "daemon-a",
                    "tunnel": {"enabled": True},
                    "files": {"enabled": True, "mode": "ro"},
                    "oar": {"enabled": False},
                }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class _HandlerB(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            nonlocal hits_b
            hits_b += 1
            body = json.dumps(
                {
                    "app_name": "daemon-b",
                    "tunnel": {"enabled": True},
                    "files": {"enabled": False, "mode": "none"},
                    "oar": {"enabled": False},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv_a = HTTPServer(("127.0.0.1", 0), _HandlerA)
    srv_b = HTTPServer(("127.0.0.1", 0), _HandlerB)
    threading.Thread(target=srv_a.serve_forever, daemon=True).start()
    threading.Thread(target=srv_b.serve_forever, daemon=True).start()
    url_a = f"http://127.0.0.1:{srv_a.server_address[1]}"
    url_b = f"http://127.0.0.1:{srv_b.server_address[1]}"

    # Fake ssh script that serves ro/no-oar for host-a and rw/oar for host-b
    ssh_swap_script = tmp_path / "p22_swap_ssh.py"
    ssh_swap_script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "spec = sys.argv[sys.argv.index('-L') + 1]\n"
        "local_port = int(spec.split(':')[1])\n"
        "dest = sys.argv[-1]\n"
        "is_host_a = 'host-a' in dest\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        if self.path == '/healthz':\n"
        "            body = b'{\"status\":\"ok\"}'\n"
        "        elif is_host_a:\n"
        "            body = json.dumps({'tunnel':{'enabled':True},"
        "'files':{'enabled':True,'mode':'ro'},'oar':{'enabled':False}}).encode()\n"
        "        else:\n"
        "            body = json.dumps({'tunnel':{'enabled':True},"
        "'files':{'enabled':True,'mode':'rw'},'oar':{'enabled':True}}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', local_port), H).serve_forever()\n"
    )
    ssh_swap_script.chmod(ssh_swap_script.stat().st_mode | stat.S_IEXEC)

    descs = _sample_descriptors()
    descs["vm_no_o4"] = {
        **descs["custom_cloud_vm"],
        "backend": "vm_no_o4",
        "connection": {**descs["custom_cloud_vm"]["connection"], "transfer": None},
    }
    fake = _FakeOpenSolModule(descs)
    same_ssh_dial = DaemonDialConfig(
        mode="ssh_forward",
        control_token="swap-tok",
        enable_files=True,
        files_mode="rw",
        enable_oar=True,
    )
    ssh_a = MachineBackendProfile(
        profile_id="ssh-host-a",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "user@host-a", "program": str(ssh_swap_script)},
        daemon_dial=same_ssh_dial,
    )
    ssh_b = MachineBackendProfile(
        profile_id="ssh-host-b",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "user@host-b", "program": str(ssh_swap_script)},
        daemon_dial=same_ssh_dial,
    )
    vm_normal = MachineBackendProfile(
        profile_id="vm-normal",
        backend="vm_no_o4",
        ownership_mode="managed",
        opensol_config={"api_key": "k-norm"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=url_a,
            control_token="tok-a",
            enable_files=True,
            files_mode="rw",
            enable_oar=True,
        ),
    )
    vm_alt = MachineBackendProfile(
        profile_id="vm-alt",
        backend="vm_no_o4",
        ownership_mode="managed",
        opensol_config={"api_key": "k-alt"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=url_b,
            control_token="tok-b",
            enable_files=True,
            files_mode="rw",
            enable_oar=True,
        ),
    )
    vm_ssh_template_alt = MachineBackendProfile(
        profile_id="vm-ssh-tmpl-alt",
        backend="vm_no_o4",
        ownership_mode="managed",
        opensol_config={"api_key": "k-norm"},
        daemon_dial=DaemonDialConfig(
            mode="direct_http",
            endpoint_template=url_b,
            control_token="tok-b",
            enable_files=True,
            files_mode="rw",
            enable_oar=True,
        ),
    )
    rt = OpenSolMachineRuntime(
        profiles={"ssh": ssh_a, "vm_no_o4": vm_normal}, opensol_module=fake
    )
    try:
        # (a) Swapping default ssh-host-a -> ssh-host-b (identical daemon_dial!) MUST invalidate
        #     cached daemon caps for unbound machine h_ssh!
        h_ssh = MachineHandle(
            machine_id="m_ssh_swap_unbound",
            backend_type="ssh",
            namespace="ns1",
            resource_group_id="rg1",
            ownership_mode="attached",
        )
        await rt.get_control_endpoint(h_ssh)
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "ro"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is False

        rt.register_profile(ssh_b, default_for_backend=True, boot_registered=False)
        # Immediately invalidated -> capabilities() reflects ssh_b defaults (NOT stale host-a ro!)
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "rw"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is True
        await rt.get_control_endpoint(h_ssh)
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).files.mode == "rw"
        assert rt.capabilities("ssh", machine_id=h_ssh.machine_id).daemon.supports_oar is True

        # (b) Ad-hoc profile= and dial_mode= overrides MUST NOT pollute cached caps for h_vm!
        h_vm = await rt.create(
            MachineCreateSpec(
                machine_id="m_vm_override_iso",
                backend_type="vm_no_o4",
                namespace="ns1",
                resource_group_id="rg1",
                ownership_mode="managed",
            )
        )
        await rt.get_control_endpoint(h_vm)
        assert hits_a == 1
        c_init = rt.capabilities("vm_no_o4", machine_id=h_vm.machine_id)
        assert c_init.files.enabled is True
        assert c_init.files.mode == "ro"
        assert c_init.daemon.supports_oar is False
        assert c_init.daemon.app_name == "daemon-a"

        # Ad-hoc profile=vm_alt hits HandlerB (files.enabled=False, app_name='daemon-b')
        await rt.get_control_endpoint(h_vm, profile=vm_alt)
        assert hits_b == 1
        # Ad-hoc dial_mode="ssh_forward" ONLY (profile=None!) while HandlerA returns override
        # caps MUST bypass cache & MUST NOT overwrite h_vm's normal direct_http cached caps!
        handler_a_mode["override"] = True
        await rt.get_control_endpoint(h_vm, dial_mode="ssh_forward")
        assert hits_a == 2
        handler_a_mode["override"] = False
        # Ad-hoc dial_mode + alt profile together
        await rt.get_control_endpoint(h_vm, dial_mode="ssh_forward", profile=vm_ssh_template_alt)
        assert hits_b == 2

        # Normal profile capabilities() AND acquire() MUST retain daemon-a's cached live caps
        # (NOT overwritten by ad-hoc overrides AND NOT dropped back to optimistic rw/oar=True)!
        c_norm = rt.capabilities("vm_no_o4", machine_id=h_vm.machine_id)
        assert c_norm.files.enabled is True
        assert c_norm.files.mode == "ro"
        assert c_norm.daemon.supports_oar is False
        assert c_norm.daemon.app_name == "daemon-a"
        async with await rt.acquire(h_vm, enable_keepalive=False) as lease:
            assert lease.capabilities.files.enabled is True
            assert lease.capabilities.files.mode == "ro"
            assert lease.capabilities.daemon.supports_oar is False
            assert lease.capabilities.daemon.app_name == "daemon-a"

        # Re-calling get_control_endpoint(h_vm) hits the preserved normal cache entry (no probe!)
        await rt.get_control_endpoint(h_vm)
        assert hits_a == 2

        # Permissive vm_rw_other (enable_files=True, files_mode='rw', enable_oar=True) MUST ignore
        # h_vm's restricted cached daemon-a caps on BOTH capabilities() AND acquire()!
        vm_rw_other = MachineBackendProfile(
            profile_id="vm-rw-other",
            backend="vm_no_o4",
            ownership_mode="managed",
            opensol_config={"api_key": "k-rw-other"},
            daemon_dial=DaemonDialConfig(
                mode="direct_http",
                endpoint_template=url_b,
                control_token="tok-b",
                enable_files=True,
                files_mode="rw",
                enable_oar=True,
            ),
        )
        c_other = rt.capabilities("vm_no_o4", profile=vm_rw_other, machine_id=h_vm.machine_id)
        assert c_other.files.mode == "rw"
        assert c_other.daemon.supports_oar is True
        assert c_other.daemon.app_name is None
        async with await rt.acquire(
            h_vm, enable_keepalive=False, profile=vm_rw_other
        ) as lease_other:
            assert lease_other.capabilities.files.mode == "rw"
            assert lease_other.capabilities.daemon.supports_oar is True
            assert lease_other.capabilities.daemon.app_name is None
    finally:
        await rt.aclose()
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()

    # 3. P3-1: Closed-port fast-path re-probe when existing.capabilities is None wraps errors
    #    into MachineUnavailableError and cleans up both process & caps entries for SSH & local!
    dlock = asyncio.Lock()
    closed_port_ssh = allocate_loopback_port()
    p_ssh_broken = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        "exec sleep 30",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert p_ssh_broken.stderr is not None
    stderr_task_ssh = asyncio.create_task(p_ssh_broken.stderr.read())
    ssh_reprobe_prof = MachineBackendProfile(
        profile_id="ssh-reprobe-fail",
        backend="ssh",
        ownership_mode="attached",
        opensol_config={"destination": "u@h"},
        daemon_dial=DaemonDialConfig(mode="ssh_forward", ssh_host="h", control_token="tok"),
    )
    h_ssh_fail = MachineHandle(
        machine_id="m_ssh_reprobe_fail",
        backend_type="ssh",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="attached",
    )
    ssh_sig = (
        "h",
        8780,
        None,
        "ssh",
        None,
        None,
        "tok",
        (),
        None,
    )
    ssh_ep_closed = ControlEndpoint(
        control_url=f"http://127.0.0.1:{closed_port_ssh}",
        control_token="tok",
        dial_mode="ssh_forward",
    )
    ssh_procs: dict[str, ManagedSshForward] = {
        h_ssh_fail.machine_id: ManagedSshForward(
            proc=p_ssh_broken,
            endpoint=ssh_ep_closed,
            port=closed_port_ssh,
            stderr_task=stderr_task_ssh,
            capabilities=None,
            dial_signature=ssh_sig,
        )
    }
    caps_map: dict[str, Any] = {h_ssh_fail.machine_id: ("stale", "fp", "pfp")}
    with pytest.raises(MachineUnavailableError, match="failed /v1/capabilities re-probe"):
        await ensure_ssh_forward(
            handle=h_ssh_fail,
            profile=ssh_reprobe_prof,
            token="tok",
            daemon_lock=dlock,
            ssh_forward_procs=ssh_procs,
            daemon_caps_by_machine=caps_map,
        )
    assert h_ssh_fail.machine_id not in ssh_procs
    assert h_ssh_fail.machine_id not in caps_map
    assert p_ssh_broken.returncode is not None

    closed_port_local = allocate_loopback_port()
    p_local_broken = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        "exec sleep 30",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    local_reprobe_prof = MachineBackendProfile(
        profile_id="local-reprobe-fail",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            daemon_binary="/bin/true",
            control_token="tok",
            enable_files=True,
            files_mode="rw",
            enable_oar=False,
        ),
    )
    h_local_fail = MachineHandle(
        machine_id="m_local_reprobe_fail",
        backend_type="local",
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode="managed",
    )
    local_sig = (
        "/bin/true",
        (),
        None,
        "tok",
        (),
        True,
        "rw",
        False,
        None,
        local_reprobe_prof.daemon_dial.oar_runner_cmd,
    )
    local_ep_closed = ControlEndpoint(
        control_url=f"http://127.0.0.1:{closed_port_local}",
        control_token="tok",
        dial_mode="local_uds",
    )
    local_procs: dict[str, ManagedDaemon] = {
        h_local_fail.machine_id: ManagedDaemon(
            proc=p_local_broken,
            endpoint=local_ep_closed,
            port=closed_port_local,
            capabilities=None,
            dial_signature=local_sig,
        )
    }
    caps_map_local: dict[str, Any] = {h_local_fail.machine_id: ("stale", "fp", "pfp")}
    with pytest.raises(MachineUnavailableError, match="failed /v1/capabilities re-probe"):
        await ensure_local_daemon(
            handle=h_local_fail,
            profile=local_reprobe_prof,
            layout={"runtime_dir": str(tmp_path), "workspace_dir": str(tmp_path)},
            default_daemon_binary="/bin/true",
            default_daemon_args=(),
            default_oar_sessions_root=None,
            daemon_lock=dlock,
            daemon_procs=local_procs,
            daemon_caps_by_machine=caps_map_local,
        )
    assert h_local_fail.machine_id not in local_procs
    assert h_local_fail.machine_id not in caps_map_local
    assert p_local_broken.returncode is not None
