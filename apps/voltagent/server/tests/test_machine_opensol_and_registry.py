"""Unit tests for MachineBackend models, registry, OpenSolMachineBackend, and dial modes."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from voltagent.machine import (
    ControlEndpoint,
    MachineBackendCapabilities,
    MachineBackendProfile,
    MachineBackendRegistry,
    MachineConfigError,
    MachineCreateSpec,
    MachineHandle,
    MachineLostError,
    MachineUnavailableError,
    OpenSolMachineBackend,
    create_default_registry,
    project_sleep_behavior,
)

# ---------------------------------------------------------------------------
# Strict Contract-Faithful Fake OpenSOL SDK Module (exact opensol/config.py API)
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
class _FakeSandboxInfo:
    sandbox: _FakeSandboxRef
    state: str
    native_state: str = ""
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class _FakeExecResult:
    stdout: bytes
    stderr: bytes
    exit_code: int | None = 0
    signal: int | None = None

    @property
    def success(self) -> bool:
        return self.exit_code == 0


@dataclass(frozen=True)
class _FakeLocalConfig:
    backend: str = field(default="local", init=False)


@dataclass(frozen=True)
class _FakeSshConfig:
    destination: str
    port: int | None = None
    identity_file: str | None = None
    config_file: str | None = None
    program: str = "ssh"
    backend: str = field(default="ssh", init=False)


@dataclass(frozen=True)
class _FakeDockerConfig:
    endpoint: str | None = None
    backend: str = field(default="docker", init=False)


@dataclass(frozen=True)
class _FakeE2bConfig:
    api_key: str
    api_endpoint: str = "https://api.e2b.app"
    request_timeout: float = 30.0
    sandbox_domain: str = "e2b.app"
    envd_endpoint: str | None = None
    backend: str = field(default="e2b", init=False)


@dataclass(frozen=True)
class _FakeAgentSandboxConfig:
    namespace: str = "default"
    context: str | None = None
    kubeconfig: str | None = None
    program: str = "kubectl"
    request_timeout: float = 30.0
    backend: str = field(default="agent-sandbox", init=False)


@dataclass(frozen=True)
class _FakeOpenShellConfig:
    endpoint: str
    bearer_token: str | None = None
    ca_certificate: str | None = None
    client_certificate: str | None = None
    client_key: str | None = None
    request_timeout: float = 30.0
    workspace: str = "default"
    backend: str = field(default="openshell", init=False)


@dataclass(frozen=True)
class _FakeSandboxdConfig:
    endpoint: str
    bearer_token: str | None = None
    ca_certificate: str | None = None
    client_certificate: str | None = None
    client_key: str | None = None
    request_timeout: float = 30.0
    backend: str = field(default="sandboxd", init=False)


@dataclass(frozen=True)
class _FakeDockerSandboxSpec:
    image: str
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    working_dir: str | None = None
    host_config: dict[str, Any] | None = None
    name: str | None = field(default=None, kw_only=True)
    labels: dict[str, str] = field(default_factory=dict, kw_only=True)


@dataclass(frozen=True)
class _FakeE2bSandboxSpec:
    template: str = "base"
    sandbox_timeout: int = 300
    auto_pause: bool = False
    env: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, str] = field(default_factory=dict)
    name: str | None = field(default=None, kw_only=True)
    labels: dict[str, str] = field(default_factory=dict, kw_only=True)


@dataclass(frozen=True)
class _FakeAgentSandboxSpec:
    pod_template: dict[str, Any]
    volume_claim_templates: list[dict[str, Any]] = field(default_factory=list)
    service: bool = True
    name: str | None = field(default=None, kw_only=True)
    labels: dict[str, str] = field(default_factory=dict, kw_only=True)


@dataclass(frozen=True)
class _FakeOpenShellSandboxSpec:
    workload_template: str | None = None
    spec_protobuf: bytes | None = None
    name: str | None = field(default=None, kw_only=True)
    labels: dict[str, str] = field(default_factory=dict, kw_only=True)


class _FakeOpenSolModule:
    """Contract-strict in-memory double matching ``opensol/config.py`` and ``opensol/_async.py``."""

    SdkError = _FakeSdkError
    NotFoundError = _FakeNotFoundError
    ConflictError = _FakeConflictError
    PermissionError = _FakePermissionError
    TransportError = _FakeTransportError
    TimeoutError = _FakeTimeoutError
    InvalidArgumentError = _FakeInvalidArgumentError
    UnsupportedError = _FakeUnsupportedError
    BackendError = _FakeBackendError
    SandboxRef = _FakeSandboxRef

    LocalConfig = _FakeLocalConfig
    SshConfig = _FakeSshConfig
    DockerConfig = _FakeDockerConfig
    E2bConfig = _FakeE2bConfig
    AgentSandboxConfig = _FakeAgentSandboxConfig
    OpenShellConfig = _FakeOpenShellConfig
    SandboxdConfig = _FakeSandboxdConfig

    DockerSandboxSpec = _FakeDockerSandboxSpec
    E2bSandboxSpec = _FakeE2bSandboxSpec
    AgentSandboxSpec = _FakeAgentSandboxSpec
    OpenShellSandboxSpec = _FakeOpenShellSandboxSpec

    def __init__(self, *, support_e2b_set_timeout: bool = True) -> None:
        self.sandboxes: dict[tuple[str, str], dict[str, Any]] = {}
        self.next_id = 1
        self.created_specs: list[Any] = []
        self.exec_calls: list[dict[str, Any]] = []
        self.start_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.set_timeout_calls: list[tuple[str, int]] = []
        self.inspect_error: Exception | None = None
        self.start_conflict_once: set[str] = set()
        self.initial_state_override: dict[str, str] = {}
        self.delete_linger_polls: dict[str, int] = {}
        self.exec_override: Callable[[Any, bytes], _FakeExecResult] | None = None
        self.support_e2b_set_timeout = support_e2b_set_timeout

        module = self

        class AsyncBackend:
            def __init__(self, config: Any) -> None:
                self.config = config
                self.backend = config.backend

        class AsyncSandbox:
            def __init__(self, ref: _FakeSandboxRef) -> None:
                self.ref = ref
                if ref.backend == "e2b" and module.support_e2b_set_timeout:
                    self.set_timeout = self._set_timeout

            async def inspect(self) -> _FakeSandboxInfo:
                if module.inspect_error is not None:
                    raise module.inspect_error
                key = (self.ref.backend, self.ref.id)
                rec = module.sandboxes.get(key)
                if rec is None:
                    raise _FakeNotFoundError(f"sandbox {self.ref.id} not found")
                if rec.get("deleting_polls_left", 0) > 0:
                    rec["deleting_polls_left"] -= 1
                    if rec["deleting_polls_left"] == 0:
                        del module.sandboxes[key]
                    return _FakeSandboxInfo(
                        sandbox=self.ref,
                        state="deleting",
                        native_state="deleting",
                        labels=dict(rec["labels"]),
                    )
                return _FakeSandboxInfo(
                    sandbox=self.ref,
                    state=rec["state"],
                    native_state=rec["state"],
                    labels=dict(rec["labels"]),
                )

            async def start(self) -> None:
                rec = module.sandboxes.get((self.ref.backend, self.ref.id))
                if rec is None:
                    raise _FakeNotFoundError(f"sandbox {self.ref.id} not found")
                if self.ref.id in module.start_conflict_once:
                    module.start_conflict_once.remove(self.ref.id)
                    raise _FakeConflictError("stop in progress")
                module.start_calls.append(self.ref.id)
                if rec["state"] != "failed":
                    rec["state"] = "running"

            async def stop(self) -> None:
                rec = module.sandboxes.get((self.ref.backend, self.ref.id))
                if rec is None:
                    raise _FakeNotFoundError(f"sandbox {self.ref.id} not found")
                module.stop_calls.append(self.ref.id)
                rec["state"] = "stopped"

            async def delete(self) -> None:
                module.delete_calls.append(self.ref.id)
                key = (self.ref.backend, self.ref.id)
                rec = module.sandboxes.get(key)
                if rec is None:
                    raise _FakeNotFoundError(f"sandbox {self.ref.id} already deleted")
                linger = module.delete_linger_polls.get(self.ref.id, 0)
                if linger > 0:
                    rec["state"] = "deleting"
                    rec["deleting_polls_left"] = linger
                else:
                    del module.sandboxes[key]

            async def _set_timeout(self, ttl_seconds: int) -> None:
                module.set_timeout_calls.append((self.ref.id, ttl_seconds))

        class AsyncSandboxManager:
            def __init__(self, backend: AsyncBackend) -> None:
                self.backend = backend.backend

            def get(self, ref: _FakeSandboxRef) -> AsyncSandbox:
                return AsyncSandbox(ref)

            async def create(self, spec: Any) -> AsyncSandbox:
                module.created_specs.append(spec)
                sid = f"sbx_{module.next_id:04d}"
                module.next_id += 1
                default_state = "stopped" if self.backend == "docker" else "running"
                state = module.initial_state_override.get(self.backend, default_state)
                module.sandboxes[(self.backend, sid)] = {
                    "state": state,
                    "labels": dict(spec.labels),
                }
                return AsyncSandbox(_FakeSandboxRef(self.backend, sid))

        class AsyncConnection:
            def __init__(
                self,
                source: Any,
                *,
                target: _FakeSandboxRef | None = None,
            ) -> None:
                self.source = source
                self.target = target

            async def exec(
                self,
                argv: list[str],
                *,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                stdin: bytes = b"",
                timeout: float | None = None,  # noqa: ASYNC109
            ) -> _FakeExecResult:
                module.exec_calls.append(
                    {
                        "mode": "exec",
                        "source_backend": getattr(self.source, "backend", None),
                        "target": self.target,
                        "argv": argv,
                        "cwd": cwd,
                        "env": env,
                        "stdin": stdin,
                        "timeout": timeout,
                    }
                )
                if module.exec_override is not None:
                    return module.exec_override(argv, stdin)
                joined = b" ".join(a.encode() for a in argv)
                return _FakeExecResult(stdout=b"ok:" + joined, stderr=b"")

            async def shell(
                self,
                script: str,
                *,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                stdin: bytes = b"",
                timeout: float | None = None,  # noqa: ASYNC109
            ) -> _FakeExecResult:
                module.exec_calls.append(
                    {
                        "mode": "shell",
                        "source_backend": getattr(self.source, "backend", None),
                        "target": self.target,
                        "script": script,
                        "cwd": cwd,
                        "env": env,
                        "stdin": stdin,
                        "timeout": timeout,
                    }
                )
                if module.exec_override is not None:
                    return module.exec_override(script, stdin)
                return _FakeExecResult(stdout=script.encode(), stderr=b"")

        self.AsyncBackend = AsyncBackend
        self.AsyncSandboxManager = AsyncSandboxManager
        self.AsyncConnection = AsyncConnection


# ---------------------------------------------------------------------------
# Sync FS Helpers (kept outside async test bodies per ruff ASYNC230/ASYNC240)
# ---------------------------------------------------------------------------


def _is_dir_with_mode(path: str, mode: int) -> bool:
    p = Path(path)
    return p.is_dir() and stat.S_IMODE(p.stat().st_mode) == mode


def _same_resolved_path(a: str, b: str) -> bool:
    return Path(a).resolve() == Path(b).resolve()


def _is_relative_to(child: str, parent: Path) -> bool:
    return Path(child).resolve().is_relative_to(parent.resolve())


def _path_exists(path: str) -> bool:
    return Path(path).exists()


def _touch_file(dir_path: str, filename: str) -> None:
    p = Path(dir_path)
    p.mkdir(parents=True, exist_ok=True)
    (p / filename).write_text("marker", encoding="utf-8")


def _write_executable(path: Path, script: str) -> None:
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _bind_loopback_listener() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = int(sock.getsockname()[1])
    return sock, port


# ---------------------------------------------------------------------------
# Models, Capability Projection, and Registry Tests
# ---------------------------------------------------------------------------


def test_machine_handle_ref_roundtrip_and_credential_safety() -> None:
    handle = MachineHandle(
        machine_id="m_01",
        backend_type="e2b",
        namespace="ns1",
        resource_group_id="rg1",
        profile_id="e2b-prod",
        sandbox_id="sbx_abc123",
    )
    raw = handle.to_machine_ref()
    parsed_json = json.loads(raw)
    assert parsed_json == {
        "v": 1,
        "profile_id": "e2b-prod",
        "sandbox_ref": {"backend": "e2b", "id": "sbx_abc123"},
        "local_layout": None,
        "connection_endpoint": None,
    }

    restored = MachineHandle.from_machine_ref(
        raw,
        machine_id="m_01",
        backend_type="e2b",
        namespace="ns1",
        resource_group_id="rg1",
    )
    assert restored == handle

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

    # MachineBackendProfile redacts secrets from repr().
    prof = MachineBackendProfile(
        profile_id="p1",
        backend="e2b",
        backend_config={"api_key": "super-secret-e2b-key"},
        control_token="super-secret-ctrl-token",
    )
    rendered = repr(prof)
    assert "super-secret-e2b-key" not in rendered
    assert "super-secret-ctrl-token" not in rendered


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
        dial_mode="e2b_port",
    )
    assert (
        ep_https.tunnel_stream_ws_url("tun999")
        == "wss://8780-sbx1.e2b.app/base/v1/tunnels/tun999/stream"
    )

    with pytest.raises(MachineConfigError):
        ep_http.tunnel_stream_ws_url("bad/id")


def test_sleep_behavior_projection_and_default_registry() -> None:
    assert project_sleep_behavior(None) == "never"
    assert project_sleep_behavior({"preserves_memory": True}) == "hibernate_on_idle"
    assert project_sleep_behavior({"preserves_memory": False}) == "ephemeral"

    reg = create_default_registry(prefer_opensol=False, transportd_binary="/opt/bin/td")
    assert reg.registered_types() == (
        "local",
        "docker",
        "e2b",
        "openshell",
        "agent-sandbox",
        "ssh",
    )
    caps = reg.list_capabilities()
    assert caps["local"].sleep_behavior == "never"
    assert caps["local"].supports_keep_awake is False
    assert caps["ssh"].sleep_behavior == "never"
    assert caps["ssh"].supports_keep_awake is False
    assert caps["e2b"].sleep_behavior == "hibernate_on_idle"
    assert caps["e2b"].native_idle_ttl is True
    assert caps["docker"].sleep_behavior == "ephemeral"
    assert caps["docker"].native_idle_ttl is False
    assert caps["openshell"].sleep_behavior == "ephemeral"
    assert caps["agent-sandbox"].sleep_behavior == "ephemeral"

    # Duplicate registration fails unless replace=True.
    with pytest.raises(MachineConfigError):
        reg.register(OpenSolMachineBackend("local", prefer_opensol=False))
    reg.register(OpenSolMachineBackend("local", prefer_opensol=False), replace=True)

    with pytest.raises(MachineConfigError):
        reg.get("nonexistent")

    assert isinstance(caps["docker"], MachineBackendCapabilities)
    assert "docker" in reg

    empty_reg = MachineBackendRegistry()
    assert empty_reg.registered_types() == ()
    assert "local" not in empty_reg


# ---------------------------------------------------------------------------
# Built-In Local Backend Adapter & Local OpenSOL Exec Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_backend_lifecycle_exec_bounds_timeout_and_lost(tmp_path: Path) -> None:
    profile = MachineBackendProfile(
        profile_id="local-test",
        backend="local",
        local_root=str(tmp_path / "machines"),
    )
    backend = OpenSolMachineBackend("local", default_profile=profile, prefer_opensol=False)
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_local_1",
            namespace="ns_a",
            resource_group_id="rg_1",
            backend_type="local",
        )
    )
    assert handle.local_layout is not None
    workspace = handle.local_layout["workspace_dir"]
    home_dir = handle.local_layout["home_dir"]
    assert _is_dir_with_mode(workspace, 0o700)

    inspected = await backend.inspect(handle)
    assert inspected.state == "running"

    # Empty argv rejected cleanly with MachineConfigError.
    with pytest.raises(MachineConfigError, match="non-empty"):
        await backend.exec(handle, [])

    # Verify cwd=workspace, HOME=home_dir, stdin passthrough.
    probe_code = (
        "import os, sys; print(os.getcwd()); print(os.environ['HOME']); print(sys.stdin.read())"
    )
    res = await backend.exec(
        handle,
        ["python3", "-c", probe_code],
        stdin=b"hello-stdin",
    )
    assert res.exit_code == 0
    assert not res.timed_out
    lines = res.stdout.decode().splitlines()
    assert _same_resolved_path(lines[0], workspace)
    assert _same_resolved_path(lines[1], home_dir)
    assert lines[2] == "hello-stdin"

    # Verify bounded output truncation.
    trunc_res = await backend.exec(
        handle,
        ["python3", "-c", "print('A' * 5000)"],
        max_output_bytes=128,
    )
    assert trunc_res.exit_code == 0
    assert trunc_res.truncated is True
    assert len(trunc_res.stdout) == 128

    # Verify timeout terminates process group cleanly.
    to_res = await backend.exec(
        handle,
        "sleep 10",
        shell=True,
        timeout_seconds=0.15,
    )
    assert to_res.timed_out is True
    assert to_res.exit_code == -1

    # Deleting workspace externally surfaces honest MachineLostError (never silently recreated).
    shutil.rmtree(workspace)
    with pytest.raises(MachineLostError):
        await backend.inspect(handle)
    with pytest.raises(MachineLostError):
        await backend.exec(handle, ["echo", "hi"])

    await backend.destroy(handle)
    assert not _path_exists(handle.local_layout["root_dir"])


@pytest.mark.asyncio
async def test_local_backend_exec_via_opensol_and_out_of_root_harness_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    fake = _FakeOpenSolModule()
    # Placing local_root inside $HOME triggers out-of-root harness-sessions fallback
    # marked oar_sessions_owned="true", which destroy() MUST remove cleanly.
    profile = MachineBackendProfile(
        profile_id="local-opensol",
        backend="local",
        local_root=str(fake_home / "machines"),
    )
    backend = OpenSolMachineBackend("local", default_profile=profile, opensol_module=fake)
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_loc_os",
            namespace="ns_loc",
            resource_group_id="rg_loc",
            backend_type="local",
        )
    )
    assert handle.local_layout is not None
    oar_root = handle.local_layout["oar_sessions_root"]
    assert handle.local_layout["oar_sessions_owned"] == "true"
    assert not _is_relative_to(oar_root, fake_home)
    # Simulate transportd creating session files inside the owned out-of-root dir.
    _touch_file(oar_root, "session.state")
    assert _path_exists(oar_root)

    res_argv = await backend.exec(handle, ["echo", "local-os"], stdin=b"in")
    assert res_argv.exit_code == 0
    assert res_argv.stdout == b"ok:echo local-os"
    assert fake.exec_calls[-1]["source_backend"] == "local"
    assert fake.exec_calls[-1]["cwd"] == handle.local_layout["workspace_dir"]
    assert fake.exec_calls[-1]["env"]["HOME"] == handle.local_layout["home_dir"]

    res_sh = await backend.exec(handle, "echo hi", shell=True)
    assert res_sh.stdout == b"echo hi"
    assert fake.exec_calls[-1]["mode"] == "shell"

    with pytest.raises(MachineConfigError, match="non-empty"):
        await backend.exec(handle, [])

    await backend.destroy(handle)
    assert not _path_exists(handle.local_layout["root_dir"])
    assert not _path_exists(oar_root)


# ---------------------------------------------------------------------------
# OpenSOL SDK Integration Tests (All 6 Backends + Edge Cases)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_opensol_docker_lifecycle_conflict_retry_profile_isolation_and_reload() -> None:
    fake = _FakeOpenSolModule()
    shared_profile = MachineBackendProfile(
        profile_id="docker-dev",
        backend="docker",
        default_sandbox_spec={
            "image": "python:3.12-slim",
            "labels": {"env": "dev"},
            "env": {"BASE_VAR": "from-profile"},
        },
        transport_dial_mode="docker_net",
        control_token="ctrl-tok",
        backend_config={"control_host": "10.0.0.5"},
    )
    backend = OpenSolMachineBackend(
        "docker",
        default_profile=shared_profile,
        opensol_module=fake,
        readiness_poll_interval=0.01,
    )

    # Create m_override with a per-machine spec.profile sharing profile_id="docker-dev"
    # and a unique profile_id — MUST NOT overwrite or leak into shared profile lookup,
    # and MUST be evicted on destroy() (verified strictly via public get_control_endpoint).
    override_profile = MachineBackendProfile(
        profile_id="docker-dev",
        backend="docker",
        default_sandbox_spec={"image": "python:3.13-slim"},
        transport_dial_mode="docker_net",
        control_token="override-tok",
        backend_config={"control_host": "10.9.9.9"},
    )
    h_override = await backend.create(
        MachineCreateSpec(
            machine_id="m_override",
            namespace="ns_1",
            resource_group_id="rg_1",
            backend_type="docker",
            profile=override_profile,
        )
    )
    assert (await backend.get_control_endpoint(h_override)).control_url == "http://10.9.9.9:8780"
    # Unrelated handle referencing shared profile_id="docker-dev" still gets shared_profile.
    probe_shared = MachineHandle(
        machine_id="m_other",
        backend_type="docker",
        namespace="ns_1",
        resource_group_id="rg_1",
        profile_id="docker-dev",
        sandbox_id=h_override.sandbox_id,
    )
    assert (await backend.get_control_endpoint(probe_shared)).control_url == "http://10.0.0.5:8780"

    await backend.destroy(h_override)
    # After destroy(), per-machine override for m_override is evicted and falls back to shared.
    probe_post_destroy = MachineHandle(
        machine_id="m_override",
        backend_type="docker",
        namespace="ns_1",
        resource_group_id="rg_1",
        profile_id="docker-dev",
        sandbox_id="sbx_probe",
    )
    assert (
        await backend.get_control_endpoint(probe_post_destroy)
    ).control_url == "http://10.0.0.5:8780"

    unique_override = MachineBackendProfile(
        profile_id="ephemeral-only-id",
        backend="docker",
        default_sandbox_spec={"image": "python:3.13-slim"},
        transport_dial_mode="docker_net",
        control_token="override-tok-2",
        backend_config={"control_host": "10.8.8.8"},
    )
    h_unique = await backend.create(
        MachineCreateSpec(
            machine_id="m_unique",
            namespace="ns_1",
            resource_group_id="rg_1",
            backend_type="docker",
            profile=unique_override,
        )
    )
    assert (await backend.get_control_endpoint(h_unique)).control_url == "http://10.8.8.8:8780"
    # Another machine referencing profile_id="ephemeral-only-id" does NOT see unique_override.
    probe_unique = MachineHandle(
        machine_id="m_other_2",
        backend_type="docker",
        namespace="ns_1",
        resource_group_id="rg_1",
        profile_id="ephemeral-only-id",
        sandbox_id=h_unique.sandbox_id,
    )
    assert (await backend.get_control_endpoint(probe_unique)).control_url == "http://10.0.0.5:8780"
    await backend.destroy(h_unique)
    probe_unique_post = MachineHandle(
        machine_id="m_unique",
        backend_type="docker",
        namespace="ns_1",
        resource_group_id="rg_1",
        profile_id="ephemeral-only-id",
        sandbox_id="sbx_probe_2",
    )
    assert (
        await backend.get_control_endpoint(probe_unique_post)
    ).control_url == "http://10.0.0.5:8780"

    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_dk_1",
            namespace="ns_1",
            resource_group_id="rg_1",
            backend_type="docker",
            sandbox_spec={"env": {"SPEC_VAR": "from-spec"}},
            labels={"custom": "yes", "voltagent.namespace": "spoofed"},
        )
    )
    assert handle.sandbox_id is not None
    # OpenSOL Docker creates stopped container -> backend must call start().
    assert handle.sandbox_id in fake.start_calls
    created_spec = fake.created_specs[-1]
    assert isinstance(created_spec, _FakeDockerSandboxSpec)
    assert created_spec.env == {"BASE_VAR": "from-profile", "SPEC_VAR": "from-spec"}
    # Authoritative audit labels cannot be spoofed by caller labels.
    assert created_spec.labels["voltagent.namespace"] == "ns_1"
    assert created_spec.labels["voltagent.rg_id"] == "rg_1"
    assert created_spec.labels["voltagent.machine_id"] == "m_dk_1"
    assert created_spec.labels["env"] == "dev"
    assert created_spec.labels["custom"] == "yes"

    # Generalized Worker Idle Stopper stops ephemeral sandbox.
    assert await backend.stop_idle(handle) is True
    assert (await backend.inspect(handle)).state == "stopped"

    # Exec transparently wakes stopped container and retries once on ConflictError race.
    fake.start_conflict_once.add(handle.sandbox_id)
    res = await backend.exec(handle, ["echo", "hello"])
    assert res.exit_code == 0
    assert res.stdout == b"ok:echo hello"
    assert (await backend.inspect(handle)).state == "running"

    # Reload MachineHandle from serialized machine_ref on a fresh backend with register_profile().
    raw_ref = handle.to_machine_ref()
    reloaded_handle = MachineHandle.from_machine_ref(
        raw_ref,
        machine_id="m_dk_1",
        backend_type="docker",
        namespace="ns_1",
        resource_group_id="rg_1",
    )
    fresh_backend = OpenSolMachineBackend(
        "docker", opensol_module=fake, readiness_poll_interval=0.01
    )
    fresh_backend.register_profile(shared_profile)
    ep = await fresh_backend.get_control_endpoint(reloaded_handle)
    assert ep.control_url == "http://10.0.0.5:8780"
    assert ep.dial_mode == "docker_net"

    # Destroy confirms physical disappearance across linger polls and is idempotent.
    fake.delete_linger_polls[handle.sandbox_id] = 2
    await fresh_backend.destroy(reloaded_handle)
    assert ( "docker", handle.sandbox_id) not in fake.sandboxes
    await fresh_backend.destroy(reloaded_handle)


@pytest.mark.asyncio
async def test_opensol_exec_timeout_truncation_signal_and_destroy_timeout() -> None:
    fake = _FakeOpenSolModule()
    profile = MachineBackendProfile(
        profile_id="dk-exec",
        backend="docker",
        default_sandbox_spec={"image": "alpine:3.20"},
        readiness_timeout_seconds=0.06,
    )
    backend = OpenSolMachineBackend(
        "docker", default_profile=profile, opensol_module=fake, readiness_poll_interval=0.01
    )
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_dk_exec",
            namespace="ns",
            resource_group_id="rg",
            backend_type="docker",
        )
    )
    assert handle.sandbox_id is not None

    # 1. OpenSOL TimeoutError during exec -> ExecResult(timed_out=True, exit_code=-1).
    def _raise_timeout(cmd: Any, stdin: bytes) -> _FakeExecResult:
        raise _FakeTimeoutError("exec timed out")

    fake.exec_override = _raise_timeout
    res_to = await backend.exec(handle, ["sleep", "99"], timeout_seconds=0.5)
    assert res_to.timed_out is True
    assert res_to.exit_code == -1
    assert b"exec timed out" in res_to.stderr

    # 2. Output truncation + signal-killed exit code (-signal).
    def _return_signal_big(cmd: Any, stdin: bytes) -> _FakeExecResult:
        return _FakeExecResult(stdout=b"X" * 500, stderr=b"Y" * 500, exit_code=None, signal=9)

    fake.exec_override = _return_signal_big
    res_sig = await backend.exec(handle, ["boom"], max_output_bytes=64)
    assert res_sig.exit_code == -9
    assert res_sig.truncated is True
    assert len(res_sig.stdout) == 64
    assert len(res_sig.stderr) == 64

    # 3. Destroy disappearance timeout -> MachineUnavailableError.
    fake.delete_linger_polls[handle.sandbox_id] = 100
    with pytest.raises(MachineUnavailableError, match="Timed out confirming deletion"):
        await backend.destroy(handle)


@pytest.mark.asyncio
async def test_opensol_error_mapping_e2b_autopause_access_token_and_keepalive() -> None:
    fake_with_timeout = _FakeOpenSolModule(support_e2b_set_timeout=True)
    profile = MachineBackendProfile(
        profile_id="e2b-p",
        backend="e2b",
        backend_config={
            "api_key": "e2b-key",
            "sandbox_domain": "e2b.example.com",
            "e2b_access_token": "e2b-traffic-secret",
        },
        transport_dial_mode="e2b_port",
        control_port=8780,
        control_token="tok-e2b",
    )
    backend = OpenSolMachineBackend(
        "e2b",
        default_profile=profile,
        opensol_module=fake_with_timeout,
        readiness_poll_interval=0.01,
    )
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_e2b_1",
            namespace="ns",
            resource_group_id="rg",
            backend_type="e2b",
        )
    )
    assert handle.sandbox_id is not None
    # E2B defaults auto_pause=True for hibernate_on_idle (Design 07 §2.3).
    assert isinstance(fake_with_timeout.created_specs[0], _FakeE2bSandboxSpec)
    assert fake_with_timeout.created_specs[0].auto_pause is True

    # Explicit auto_pause=False override is preserved.
    h_no_pause = await backend.create(
        MachineCreateSpec(
            machine_id="m_e2b_nopause",
            namespace="ns",
            resource_group_id="rg",
            backend_type="e2b",
            sandbox_spec={"auto_pause": False},
        )
    )
    assert fake_with_timeout.created_specs[1].auto_pause is False
    await backend.destroy(h_no_pause)

    # e2b_port dial mode URL & e2b-traffic-access-token header match Design 07 §3.1.
    ep = await backend.get_control_endpoint(handle)
    assert ep.control_url == f"https://8780-{handle.sandbox_id}.e2b.example.com"
    assert ep.extra_headers == {"e2b-traffic-access-token": "e2b-traffic-secret"}

    # keep_alive calls set_timeout when exposed on sandbox.
    await backend.keep_alive(handle, ttl_seconds=600)
    assert fake_with_timeout.set_timeout_calls == [(handle.sandbox_id, 600)]

    # Transient errors MUST map to MachineUnavailableError, never MachineLostError.
    for transient_exc in (
        _FakePermissionError("denied"),
        _FakeTransportError("conn reset"),
        _FakeTimeoutError("timed out"),
        _FakeConflictError("conflict"),
    ):
        fake_with_timeout.inspect_error = transient_exc
        with pytest.raises(MachineUnavailableError):
            await backend.inspect(handle)
    fake_with_timeout.inspect_error = None

    # Terminal states and NotFoundError map honestly to MachineLostError.
    fake_with_timeout.sandboxes[("e2b", handle.sandbox_id)]["state"] = "failed"
    with pytest.raises(MachineLostError):
        await backend.inspect(handle)
    del fake_with_timeout.sandboxes[("e2b", handle.sandbox_id)]
    with pytest.raises(MachineLostError):
        await backend.inspect(handle)

    # Gap G1 fallback: when set_timeout is absent, keep_alive refreshes via start().
    fake_no_timeout = _FakeOpenSolModule(support_e2b_set_timeout=False)
    backend2 = OpenSolMachineBackend("e2b", default_profile=profile, opensol_module=fake_no_timeout)
    h2 = await backend2.create(
        MachineCreateSpec(
            machine_id="m_e2b_2", namespace="ns", resource_group_id="rg", backend_type="e2b"
        )
    )
    assert h2.sandbox_id is not None
    await backend2.keep_alive(h2, ttl_seconds=300)
    assert h2.sandbox_id in fake_no_timeout.start_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_state", "expected_match"),
    [
        ("failed", "terminal state"),
        ("creating", "Timed out"),
    ],
)
async def test_opensol_startup_failure_or_readiness_timeout_compensates_with_delete(
    initial_state: str,
    expected_match: str,
) -> None:
    fake = _FakeOpenSolModule()
    fake.initial_state_override["openshell"] = initial_state
    profile = MachineBackendProfile(
        profile_id="os-p",
        backend="openshell",
        backend_config={"endpoint": "https://os.local:443"},
        default_sandbox_spec={"workload_template": "default"},
        readiness_timeout_seconds=0.06,
    )
    backend = OpenSolMachineBackend(
        "openshell",
        default_profile=profile,
        opensol_module=fake,
        readiness_poll_interval=0.01,
    )
    with pytest.raises(MachineUnavailableError, match=expected_match):
        await backend.create(
            MachineCreateSpec(
                machine_id=f"m_os_{initial_state}",
                namespace="ns",
                resource_group_id="rg",
                backend_type="openshell",
            )
        )
    assert len(fake.delete_calls) == 1
    assert fake.sandboxes == {}


@pytest.mark.asyncio
async def test_agent_sandbox_openshell_ssh_dial_modes_and_missing_opensol_failfast() -> None:
    fake = _FakeOpenSolModule()

    # agent-sandbox with SandboxdConfig override and k8s_service dial mode.
    k8s_profile = MachineBackendProfile(
        profile_id="k8s-p",
        backend="agent-sandbox",
        backend_config={
            "namespace": "voltagent-prod",
            "sandboxd_config": {"endpoint": "https://sandboxd.svc:9090"},
        },
        default_sandbox_spec={"pod_template": {"spec": {"containers": []}}},
        transport_dial_mode="k8s_service",
        control_port=8780,
        control_token="k8s-tok",
    )
    k8s_backend = OpenSolMachineBackend(
        "agent-sandbox", default_profile=k8s_profile, opensol_module=fake
    )
    k8s_handle = await k8s_backend.create(
        MachineCreateSpec(
            machine_id="m_k8s",
            namespace="ns",
            resource_group_id="rg",
            backend_type="agent-sandbox",
        )
    )
    await k8s_backend.exec(k8s_handle, ["ls"])
    assert fake.exec_calls[-1]["source_backend"] == "sandboxd"
    k8s_ep = await k8s_backend.get_control_endpoint(k8s_handle)
    assert (
        k8s_ep.control_url
        == f"http://{k8s_handle.sandbox_id}.voltagent-prod.svc.cluster.local:8780"
    )

    # openshell_expose dial mode.
    os_profile = MachineBackendProfile(
        profile_id="os-p",
        backend="openshell",
        backend_config={
            "endpoint": "https://os.local:443",
            "exposed_endpoint": "https://exposed.os.local:8780",
        },
        default_sandbox_spec={"workload_template": "dev"},
        transport_dial_mode="openshell_expose",
        control_token="os-tok",
    )
    os_backend = OpenSolMachineBackend("openshell", default_profile=os_profile, opensol_module=fake)
    os_handle = await os_backend.create(
        MachineCreateSpec(
            machine_id="m_os", namespace="ns", resource_group_id="rg", backend_type="openshell"
        )
    )
    os_ep = await os_backend.get_control_endpoint(os_handle)
    assert os_ep.control_url == "https://exposed.os.local:8780"

    # ssh_forward dial mode.
    ssh_profile = MachineBackendProfile(
        profile_id="ssh-p",
        backend="ssh",
        backend_config={"destination": "agent@host.internal", "forward_local_port": 18780},
        transport_dial_mode="ssh_forward",
        control_token="ssh-tok",
    )
    ssh_backend = OpenSolMachineBackend("ssh", default_profile=ssh_profile, opensol_module=fake)
    ssh_handle = await ssh_backend.create(
        MachineCreateSpec(
            machine_id="m_ssh", namespace="ns", resource_group_id="rg", backend_type="ssh"
        )
    )
    assert (await ssh_backend.inspect(ssh_handle)).state == "running"
    ssh_ep = await ssh_backend.get_control_endpoint(ssh_handle)
    assert ssh_ep.control_url == "http://127.0.0.1:18780"

    # Reject unsupported dial mode / "none".
    with pytest.raises(MachineConfigError):
        await ssh_backend.get_control_endpoint(ssh_handle, dial_mode="none")
    with pytest.raises(MachineConfigError):
        await ssh_backend.get_control_endpoint(ssh_handle, dial_mode="docker_net")

    # Unknown backend_config kwarg rejected strictly by OpenSOL config constructor.
    bad_e2b = OpenSolMachineBackend(
        "e2b",
        default_profile=MachineBackendProfile(
            profile_id="bad-e2b",
            backend="e2b",
            backend_config={"api_key": "k", "unknown_extra_field": 123},
        ),
        opensol_module=fake,
    )
    with pytest.raises(MachineConfigError, match="E2bConfig"):
        await bad_e2b.create(
            MachineCreateSpec(
                machine_id="m_bad_cfg", namespace="ns", resource_group_id="rg", backend_type="e2b"
            )
        )

    # Remote backends fail fast when opensol is unavailable.
    for remote_kind in ("e2b", "openshell", "agent-sandbox", "ssh"):
        b = OpenSolMachineBackend(remote_kind, prefer_opensol=False)
        with pytest.raises(MachineUnavailableError):
            await b.create(
                MachineCreateSpec(
                    machine_id=f"m_{remote_kind}",
                    namespace="ns",
                    resource_group_id="rg",
                    backend_type=remote_kind,
                )
            )


# ---------------------------------------------------------------------------
# Built-In Docker CLI Fallback Adapter Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docker_cli_fallback_adapter_validates_flags_env_merge_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real subprocess Docker CLI fallback against a strict stub binary."""
    state_file = tmp_path / "docker_state.json"
    _write_executable(
        tmp_path / "docker",
        f"""#!/usr/bin/env python3
import json, pathlib, sys

state_path = pathlib.Path({str(state_file)!r})
state = (
    json.loads(state_path.read_text())
    if state_path.exists()
    else {{"containers": {{}}, "execs": []}}
)
cmd = sys.argv[1]

if cmd == "create":
    args = sys.argv[2:]
    labels = {{}}
    envs = {{}}
    i = 0
    while i < len(args):
        if args[i] == "--label":
            k, v = args[i + 1].split("=", 1)
            labels[k] = v
            i += 2
        elif args[i] == "-e":
            k, v = args[i + 1].split("=", 1)
            envs[k] = v
            i += 2
        elif args[i] in ("--name", "-w"):
            i += 2
        else:
            break
    image = args[i]
    cid = "ctr_001"
    state["containers"][cid] = {{
        "status": "created",
        "ip": "172.18.0.9",
        "image": image,
        "labels": labels,
        "envs": envs,
        "cmd": args[i + 1 :],
    }}
    state_path.write_text(json.dumps(state))
    print(cid)
elif cmd == "start":
    cid = sys.argv[2]
    state["containers"][cid]["status"] = "running"
    state_path.write_text(json.dumps(state))
elif cmd == "inspect":
    cid = sys.argv[-1]
    if cid not in state["containers"]:
        sys.stderr.write("Error: No such object: " + cid + "\\n")
        sys.exit(1)
    rec = state["containers"][cid]
    info = {{"State": {{"Status": rec["status"]}}, "NetworkSettings": {{"IPAddress": rec["ip"]}}}}
    print(json.dumps(info))
elif cmd == "exec":
    args = sys.argv[2:]
    assert "-i" in args, f"missing -i flag in {{args}}"
    i = 0
    exec_envs = {{}}
    exec_cwd = None
    while i < len(args):
        if args[i] == "-i":
            i += 1
        elif args[i] == "-w":
            exec_cwd = args[i + 1]
            i += 2
        elif args[i] == "-e":
            k, v = args[i + 1].split("=", 1)
            exec_envs[k] = v
            i += 2
        else:
            break
    cid = args[i]
    argv = args[i + 1 :]
    if state["containers"][cid]["status"] != "running":
        sys.stderr.write("Error: container is not running\\n")
        sys.exit(1)
    state["execs"].append({{"cid": cid, "cwd": exec_cwd, "envs": exec_envs, "argv": argv}})
    state_path.write_text(json.dumps(state))
    print("docker-exec-ok:" + sys.stdin.read() + ":" + " ".join(argv))
elif cmd == "stop":
    cid = sys.argv[2]
    state["containers"][cid]["status"] = "exited"
    state_path.write_text(json.dumps(state))
elif cmd == "rm":
    cid = sys.argv[-1]
    state["containers"].pop(cid, None)
    state_path.write_text(json.dumps(state))
""",
    )
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")

    profile = MachineBackendProfile(
        profile_id="dk-cli",
        backend="docker",
        default_sandbox_spec={
            "image": "alpine:3.20",
            "env": {"FROM_PROFILE": "1", "SHARED": "profile"},
            "labels": {"profile_lbl": "p"},
        },
        transport_dial_mode="docker_net",
        control_token="dk-tok",
    )
    backend = OpenSolMachineBackend("docker", default_profile=profile, prefer_opensol=False)
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_dk_cli",
            namespace="ns_cli",
            resource_group_id="rg_cli",
            backend_type="docker",
            sandbox_spec={"env": {"FROM_SPEC": "2", "SHARED": "spec"}},
            labels={"voltagent.namespace": "spoofed", "extra": "yes"},
        )
    )
    assert handle.sandbox_id == "ctr_001"

    recorded = _read_json(state_file)
    ctr = recorded["containers"]["ctr_001"]
    assert ctr["image"] == "alpine:3.20"
    assert ctr["envs"] == {"FROM_PROFILE": "1", "FROM_SPEC": "2", "SHARED": "spec"}
    assert ctr["labels"]["voltagent.namespace"] == "ns_cli"
    assert ctr["labels"]["voltagent.rg_id"] == "rg_cli"
    assert ctr["labels"]["voltagent.machine_id"] == "m_dk_cli"
    assert ctr["labels"]["profile_lbl"] == "p"
    assert ctr["labels"]["extra"] == "yes"

    ep = await backend.get_control_endpoint(handle)
    assert ep.control_url == "http://172.18.0.9:8780"

    assert await backend.stop_idle(handle) is True
    assert (await backend.inspect(handle)).state == "stopped"

    exec_res = await backend.exec(
        handle, ["echo", "hi"], cwd="/work", env={"FOO": "bar"}, stdin=b"payload"
    )
    assert exec_res.exit_code == 0
    assert exec_res.stdout.strip() == b"docker-exec-ok:payload:echo hi"
    assert (await backend.inspect(handle)).state == "running"

    exec_log = _read_json(state_file)["execs"][-1]
    assert exec_log == {
        "cid": "ctr_001",
        "cwd": "/work",
        "envs": {"FOO": "bar"},
        "argv": ["echo", "hi"],
    }

    await backend.destroy(handle)
    with pytest.raises(MachineLostError):
        await backend.inspect(handle)


# ---------------------------------------------------------------------------
# Local transportd Bootstrap Validation Tests (Reuse, Early-Exit, Collision)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_uds_rejects_oar_sessions_root_inside_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    profile = MachineBackendProfile(
        profile_id="local-bad-oar",
        backend="local",
        transport_dial_mode="local_uds",
        local_root=str(tmp_path / "machines"),
        oar_sessions_root=str(fake_home / "inside-home-oar"),
    )
    backend = OpenSolMachineBackend("local", default_profile=profile, prefer_opensol=False)
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_bad_oar",
            namespace="ns",
            resource_group_id="rg",
            backend_type="local",
        )
    )
    with pytest.raises(MachineConfigError, match="outside \\$HOME"):
        await backend.get_control_endpoint(handle)


@pytest.mark.asyncio
async def test_local_uds_daemon_reuse_early_exit_stderr_and_port_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # 1. Early-exit daemon surfaces stderr tail in MachineUnavailableError.
    failing_td = tmp_path / "failing-td"
    _write_executable(
        failing_td,
        """#!/usr/bin/env python3
import sys
sys.stderr.write("fatal: simulated startup error on stderr\\n")
sys.exit(2)
""",
    )
    fail_backend = OpenSolMachineBackend(
        "local",
        default_profile=MachineBackendProfile(
            profile_id="local-fail-td",
            backend="local",
            transport_dial_mode="local_uds",
            control_port=0,
            local_root=str(tmp_path / "m-fail"),
            oar_sessions_root=str(tmp_path / "oar-fail"),
            transportd_binary=str(failing_td),
            readiness_timeout_seconds=3.0,
        ),
        prefer_opensol=False,
    )
    h_fail = await fail_backend.create(
        MachineCreateSpec(
            machine_id="m_td_fail", namespace="ns", resource_group_id="rg", backend_type="local"
        )
    )
    try:
        with pytest.raises(MachineUnavailableError, match="simulated startup error on stderr"):
            await fail_backend.get_control_endpoint(h_fail)
    finally:
        await fail_backend.destroy(h_fail)
        await fail_backend.aclose()

    # 2. Explicit control_port already bound by another listener is rejected before spawn.
    sock, busy_port = _bind_loopback_listener()
    try:
        busy_backend = OpenSolMachineBackend(
            "local",
            default_profile=MachineBackendProfile(
                profile_id="local-busy-port",
                backend="local",
                transport_dial_mode="local_uds",
                control_port=busy_port,
                local_root=str(tmp_path / "m-busy"),
                oar_sessions_root=str(tmp_path / "oar-busy"),
                transportd_binary=str(failing_td),
            ),
            prefer_opensol=False,
        )
        h_busy = await busy_backend.create(
            MachineCreateSpec(
                machine_id="m_busy", namespace="ns", resource_group_id="rg", backend_type="local"
            )
        )
        try:
            with pytest.raises(MachineUnavailableError, match="already in use"):
                await busy_backend.get_control_endpoint(h_busy)
        finally:
            await busy_backend.destroy(h_busy)
            await busy_backend.aclose()
    finally:
        sock.close()

    # 3. Daemon responding 200 /healthz but 401 on /v1/files/list (foreign token) is rejected.
    wrong_tok_td = tmp_path / "wrong-tok-td"
    _write_executable(
        wrong_tok_td,
        """#!/usr/bin/env python3
import http.server, json, sys

addr = sys.argv[sys.argv.index("--control-listen") + 1]
host, port_s = addr.rsplit(":", 1)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body = json.dumps({"status": "ok"}).encode()
            self.send_response(200)
        else:
            body = json.dumps({"error": "unauthorized", "message": "foreign token"}).encode()
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

http.server.HTTPServer((host, int(port_s)), Handler).serve_forever()
""",
    )
    wrong_backend = OpenSolMachineBackend(
        "local",
        default_profile=MachineBackendProfile(
            profile_id="local-wrong-tok",
            backend="local",
            transport_dial_mode="local_uds",
            control_port=0,
            local_root=str(tmp_path / "m-wrong"),
            oar_sessions_root=str(tmp_path / "oar-wrong"),
            transportd_binary=str(wrong_tok_td),
            readiness_timeout_seconds=5.0,
        ),
        prefer_opensol=False,
    )
    h_wrong = await wrong_backend.create(
        MachineCreateSpec(
            machine_id="m_wrong", namespace="ns", resource_group_id="rg", backend_type="local"
        )
    )
    try:
        with pytest.raises(MachineUnavailableError, match="rejected our control_token"):
            await wrong_backend.get_control_endpoint(h_wrong)
    finally:
        await wrong_backend.destroy(h_wrong)
        await wrong_backend.aclose()

    # 4. Healthy stub daemon via create_default_registry(transportd_binary=..., transportd_args=...)
    #    verifies leading subcommand forwarding, ephemeral port allocation, and daemon reuse.
    spawn_log = tmp_path / "spawn_count.txt"
    good_td = tmp_path / "good-td"
    _write_executable(
        good_td,
        f"""#!/usr/bin/env python3
import http.server, json, pathlib, sys

pathlib.Path({str(spawn_log)!r}).open("a").write(f"spawn:{{sys.argv[1]}}\\n")
addr = sys.argv[sys.argv.index("--control-listen") + 1]
token = sys.argv[sys.argv.index("--control-token") + 1]
host, port_s = addr.rsplit(":", 1)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body = json.dumps({{"status": "ok"}}).encode()
            self.send_response(200)
        elif self.headers.get("Authorization") == f"Bearer {{token}}":
            body = json.dumps({{"path": ".", "entries": []}}).encode()
            self.send_response(200)
        else:
            body = json.dumps({{"error": "unauthorized"}}).encode()
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

http.server.HTTPServer((host, int(port_s)), Handler).serve_forever()
""",
    )
    reg = create_default_registry(
        prefer_opensol=False,
        local_root=str(tmp_path / "m-good"),
        oar_sessions_root=str(tmp_path / "oar-good"),
        transportd_binary=str(good_td),
        transportd_args=("daemon",),
    )
    good_backend = reg.get("local")
    h_good = await good_backend.create(
        MachineCreateSpec(
            machine_id="m_good", namespace="ns", resource_group_id="rg", backend_type="local"
        )
    )
    try:
        ep1 = await good_backend.get_control_endpoint(h_good)
        ep2 = await good_backend.get_control_endpoint(h_good)
        assert ep1 == ep2
        assert ep1.dial_mode == "local_uds"
        assert _read_lines(spawn_log) == ["spawn:daemon"]
    finally:
        await good_backend.destroy(h_good)
        await reg.aclose()
