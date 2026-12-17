"""OpenSOL-backed ``MachineBackend`` covering all 6 built-in backend kinds.

Supports ``local``, ``docker``, ``e2b``, ``openshell``, ``agent-sandbox``, and
``ssh`` (Design 07 §2-3):
- Lazily imports ``opensol`` (or accepts an injected ``opensol_module`` for
  testing) and executes through ``opensol``'s async SDK whenever available.
- Provides built-in production-safe fallback adapters for ``local`` (isolated
  per-machine directories + subprocess execution with process-group teardown)
  and ``docker`` (CLI adapter) when ``opensol`` is not installed; remote cloud
  backends fail fast with ``MachineUnavailableError``.
- Bootstraps ``voltagent-transportd`` lazily for ``local_uds`` with zero unread
  pipes (``stdout=DEVNULL``, ``stderr`` redirected to a log file under
  ``runtime_dir``), ephemeral loopback port allocation by default (and pre-spawn
  bindability + authenticated control-token ownership verification so a foreign
  daemon on the same port can never be attached), and derives per-backend
  control endpoints for ``docker_net``, ``e2b_port``, ``openshell_expose``,
  ``k8s_service``, and ``ssh_forward``.
- Never synthesizes fake sleep states and always maps unilateral external
  disappearance (``NotFoundError``, ``failed``, ``completed``) honestly to
  ``MachineLostError`` (LD-7).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from .backend import (
    VALID_OPENSOL_BACKEND_KINDS,
    ControlEndpoint,
    ExecResult,
    MachineBackendCapabilities,
    MachineBackendProfile,
    MachineConfigError,
    MachineCreateSpec,
    MachineError,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
    MachineUnavailableError,
    OpenSolBackendKind,
    TransportDialMode,
    project_sleep_behavior,
)
from .transportd_client import TransportdControlClient

logger = logging.getLogger(__name__)

_LIFECYCLE_BACKENDS: frozenset[str] = frozenset({"docker", "e2b", "openshell", "agent-sandbox"})
_TERMINAL_LOST_STATES: frozenset[str] = frozenset({"failed", "completed"})
_SAFE_LOCAL_ENV_VARS: tuple[str, ...] = ("PATH", "LANG", "TERM")
_VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "control_host",
        "control_tls",
        "exposed_endpoint",
        "forward_local_port",
        "forward_bind_host",
        "sandboxd_config",
        "e2b_access_token",
    }
)

# Static OpenSOL stop-capability projection table matching packages/opensol adapters.
_BACKEND_STOP_CAPS: dict[OpenSolBackendKind, Mapping[str, bool] | None] = {
    "local": None,
    "ssh": None,
    "e2b": {"preserves_memory": True},
    "docker": {"preserves_memory": False},
    "openshell": {"preserves_memory": False},
    "agent-sandbox": {"preserves_memory": False},
}

_BACKEND_DIAL_MODES: dict[OpenSolBackendKind, tuple[TransportDialMode, ...]] = {
    "local": ("none", "local_uds"),
    "docker": ("none", "docker_net"),
    "e2b": ("none", "e2b_port"),
    "openshell": ("none", "openshell_expose"),
    "agent-sandbox": ("none", "k8s_service"),
    "ssh": ("none", "ssh_forward"),
}

_BACKEND_DEFAULT_IDLE_SLEEP: dict[OpenSolBackendKind, int | None] = {
    "local": None,
    "ssh": None,
    "e2b": 300,
    "docker": 900,
    "openshell": 900,
    "agent-sandbox": 900,
}

_CONFIG_CLASS_NAMES: dict[OpenSolBackendKind, str] = {
    "local": "LocalConfig",
    "docker": "DockerConfig",
    "e2b": "E2bConfig",
    "openshell": "OpenShellConfig",
    "agent-sandbox": "AgentSandboxConfig",
    "ssh": "SshConfig",
}

_SPEC_CLASS_NAMES: dict[str, str] = {
    "docker": "DockerSandboxSpec",
    "e2b": "E2bSandboxSpec",
    "openshell": "OpenShellSandboxSpec",
    "agent-sandbox": "AgentSandboxSpec",
}


def _validate_path_segment(value: str, field_name: str) -> str:
    if not value or value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise MachineConfigError(f"Invalid {field_name} path segment: {value!r}")
    return value


def _is_inside_home(path_str: str) -> bool:
    raw_home = os.environ.get("HOME", "").strip()
    if not raw_home:
        return False
    abs_home = Path(os.path.abspath(raw_home))
    abs_target = Path(os.path.abspath(path_str))
    if str(abs_home) == os.sep:
        return str(abs_target) == os.sep
    if abs_target.is_relative_to(abs_home):
        return True
    real_home = abs_home.resolve()
    real_target = abs_target.resolve()
    if str(real_home) == os.sep:
        return str(real_target) == os.sep
    return real_target.is_relative_to(real_home)


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _assert_loopback_port_available(port: int) -> None:
    """Verify ``127.0.0.1:<port>`` is bindable before spawning a local daemon."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise MachineUnavailableError(
                f"Requested local_uds control_port {port} on 127.0.0.1 is already in use: {exc}",
                details={"control_port": port},
            ) from exc


def _truncate_bytes(data: bytes, limit: int) -> tuple[bytes, bool]:
    if len(data) <= limit:
        return data, False
    return data[:limit], True


def _is_docker_not_found(stderr_text: str) -> bool:
    low = stderr_text.lower()
    return "no such" in low or "not found" in low


def _normalize_command(
    command: Sequence[str] | str,
    *,
    shell: bool,
) -> tuple[bool, str | list[str]]:
    """Normalize ``command`` into ``(is_shell, script_or_argv)`` rejecting empty argv."""
    if shell or isinstance(command, str):
        script = command if isinstance(command, str) else " ".join(command)
        return True, script
    argv = list(command)
    if not argv:
        raise MachineConfigError("exec command argv must be non-empty")
    return False, argv


def _merge_sandbox_spec(
    profile: MachineBackendProfile,
    spec: MachineCreateSpec,
    *,
    backend_kind: OpenSolBackendKind,
) -> dict[str, Any]:
    """Merge ``profile.default_sandbox_spec`` + ``spec.sandbox_spec`` with deep labels/env."""
    merged: dict[str, Any] = dict(profile.default_sandbox_spec)
    merged.update(spec.sandbox_spec)

    if backend_kind == "e2b":
        # Design 07 §2.3: E2B defaults to native auto_pause memory preservation.
        merged.setdefault("auto_pause", True)

    merged_labels: dict[str, str] = {}
    for src in (
        profile.default_sandbox_spec.get("labels"),
        spec.sandbox_spec.get("labels"),
        spec.labels,
    ):
        if isinstance(src, Mapping):
            for k, v in src.items():
                merged_labels[str(k)] = str(v)
    # Authoritative VoltAgent audit/reconciliation labels (Design 07 §2.2).
    merged_labels["voltagent.namespace"] = spec.namespace
    merged_labels["voltagent.rg_id"] = spec.resource_group_id
    merged_labels["voltagent.machine_id"] = spec.machine_id
    merged["labels"] = merged_labels

    if isinstance(profile.default_sandbox_spec.get("env"), Mapping) or isinstance(
        spec.sandbox_spec.get("env"), Mapping
    ):
        merged_env: dict[str, str] = {}
        if isinstance(profile.default_sandbox_spec.get("env"), Mapping):
            merged_env.update(
                {str(k): str(v) for k, v in profile.default_sandbox_spec["env"].items()}
            )
        if isinstance(spec.sandbox_spec.get("env"), Mapping):
            merged_env.update({str(k): str(v) for k, v in spec.sandbox_spec["env"].items()})
        merged["env"] = merged_env

    return merged


async def _read_bounded_stream(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    collected = 0
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if collected < max_bytes:
            remaining = max_bytes - collected
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                collected = max_bytes
                truncated = True
            else:
                chunks.append(chunk)
                collected += len(chunk)
        else:
            truncated = True
    return b"".join(chunks), truncated


async def _terminate_process_group(proc: asyncio.subprocess.Process, *, grace: float = 1.0) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        return
    except TimeoutError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        pass


async def _run_subprocess_bounded(
    argv: Sequence[str],
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bytes = b"",
    timeout_seconds: float | None = None,
    max_output_bytes: int = 1_048_576,
) -> ExecResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise MachineUnavailableError(f"Failed to start process {argv[0]!r}: {exc}") from exc

    async def _write_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            if stdin:
                proc.stdin.write(stdin)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    stdin_task = asyncio.create_task(_write_stdin())
    stdout_task = asyncio.create_task(_read_bounded_stream(proc.stdout, max_output_bytes))
    stderr_task = asyncio.create_task(_read_bounded_stream(proc.stderr, max_output_bytes))

    timed_out = False
    try:
        if timeout_seconds is not None:
            async with asyncio.timeout(timeout_seconds):
                await proc.wait()
        else:
            await proc.wait()
    except TimeoutError:
        timed_out = True
        await _terminate_process_group(proc)
    except asyncio.CancelledError:
        await _terminate_process_group(proc)
        for task in (stdin_task, stdout_task, stderr_task):
            task.cancel()
        await asyncio.gather(stdin_task, stdout_task, stderr_task, return_exceptions=True)
        raise

    await asyncio.gather(stdin_task, return_exceptions=True)
    stdout_bytes, stdout_trunc = await stdout_task
    stderr_bytes, stderr_trunc = await stderr_task

    exit_code = -1 if timed_out else (proc.returncode if proc.returncode is not None else -1)
    return ExecResult(
        exit_code=exit_code,
        stdout=stdout_bytes,
        stderr=stderr_bytes,
        timed_out=timed_out,
        truncated=stdout_trunc or stderr_trunc,
    )


def _match_error_class(exc: BaseException, opensol_mod: Any, name: str) -> bool:
    err_cls = getattr(opensol_mod, name, None)
    return (
        isinstance(err_cls, type)
        and issubclass(err_cls, BaseException)
        and isinstance(exc, err_cls)
    )


def _create_local_layout_sync(
    local_root: str | None,
    oar_sessions_root: str | None,
    namespace: str,
    machine_id: str,
) -> dict[str, str]:
    ns = _validate_path_segment(namespace, "namespace")
    mid = _validate_path_segment(machine_id, "machine_id")
    base_root = Path(local_root or Path(tempfile.gettempdir()) / "voltagent-machines").resolve()
    root_dir = (base_root / ns / mid).resolve()
    if not root_dir.is_relative_to(base_root):
        raise MachineConfigError("Resolved local machine directory escapes local_root")

    home_dir = root_dir / "home"
    workspace_dir = root_dir / "workspace"
    runtime_dir = root_dir / "runtime"
    for directory in (root_dir, home_dir, workspace_dir, runtime_dir):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)

    layout: dict[str, str] = {
        "root_dir": str(root_dir),
        "home_dir": str(home_dir),
        "workspace_dir": str(workspace_dir),
        "runtime_dir": str(runtime_dir),
    }

    if oar_sessions_root:
        layout["oar_sessions_root"] = str(Path(oar_sessions_root).resolve())
    else:
        candidate = root_dir / "harness-sessions"
        if not _is_inside_home(str(candidate)):
            layout["oar_sessions_root"] = str(candidate)
        else:
            fallback = (
                Path(tempfile.gettempdir()).resolve() / "voltagent-harness-sessions" / ns / mid
            )
            layout["oar_sessions_root"] = str(fallback)
            layout["oar_sessions_owned"] = "true"

    return layout


def _prepare_transportd_dirs_sync(runtime_dir: str, oar_sessions_root: str) -> tuple[str, str]:
    runtime_path = Path(runtime_dir)
    runtime_path.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime_path, 0o700)
    Path(oar_sessions_root).mkdir(parents=True, exist_ok=True)
    proxy_uds = str(runtime_path / "proxy.sock")
    stderr_log = str(runtime_path / "transportd.stderr.log")
    return proxy_uds, stderr_log


def _read_stderr_tail_sync(log_path: str, max_bytes: int = 8192) -> str:
    try:
        data = Path(log_path).read_bytes()
    except OSError:
        return ""
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", errors="replace").strip()


def _remove_local_dirs_sync(layout: Mapping[str, str]) -> None:
    root_dir = layout.get("root_dir")
    if root_dir:
        root_path = Path(root_dir).resolve()
        if str(root_path) != os.sep:
            shutil.rmtree(root_path, ignore_errors=True)
    if layout.get("oar_sessions_owned") == "true":
        oar_root = layout.get("oar_sessions_root")
        if oar_root:
            oar_path = Path(oar_root).resolve()
            if str(oar_path) != os.sep:
                shutil.rmtree(oar_path, ignore_errors=True)


@dataclass
class _ManagedTransportd:
    proc: asyncio.subprocess.Process
    endpoint: ControlEndpoint
    port: int


class OpenSolMachineBackend:
    """``MachineBackend`` implementation covering all 6 OpenSOL backend kinds.

    State maintained in memory:
    - Registered shared ``MachineBackendProfile`` templates keyed by ``profile_id``
      (registered explicitly via ``register_profile`` or ``default_profile``).
    - Per-machine ephemeral profiles keyed by ``machine_id`` (isolated from the
      shared ``profile_id`` map so per-create credentials never leak across
      machines, and evicted on ``destroy()``).
    - Locally managed ``voltagent-transportd`` subprocesses spawned lazily for
      ``local_uds`` machines, torn down on ``destroy()`` or ``aclose()``.
    """

    def __init__(
        self,
        backend_kind: OpenSolBackendKind,
        *,
        default_profile: MachineBackendProfile | None = None,
        opensol_module: Any | None = None,
        prefer_opensol: bool = True,
        readiness_poll_interval: float = 0.25,
    ) -> None:
        if backend_kind not in VALID_OPENSOL_BACKEND_KINDS:
            raise MachineConfigError(f"Unsupported OpenSOL backend kind: {backend_kind!r}")
        if default_profile is not None and default_profile.backend != backend_kind:
            raise MachineConfigError(
                f"Profile '{default_profile.profile_id}' backend '{default_profile.backend}' "
                f"does not match OpenSolMachineBackend('{backend_kind}')"
            )
        self._backend_kind: OpenSolBackendKind = backend_kind
        self._default_profile = default_profile
        self._prefer_opensol = prefer_opensol
        self._readiness_poll_interval = max(0.01, readiness_poll_interval)
        self._opensol_resolved: bool = opensol_module is not None
        self._opensol_cache: Any | None = opensol_module

        self._profiles_by_id: dict[str, MachineBackendProfile] = {}
        self._profiles_by_machine: dict[str, MachineBackendProfile] = {}
        if default_profile is not None:
            self._profiles_by_id[default_profile.profile_id] = default_profile

        self._transportd_lock = asyncio.Lock()
        self._transportd_procs: dict[str, _ManagedTransportd] = {}

    @property
    def backend_type(self) -> str:
        return self._backend_kind

    def register_profile(self, profile: MachineBackendProfile) -> None:
        """Register a shared ephemeral ``MachineBackendProfile`` by ``profile_id``."""
        if profile.backend != self._backend_kind:
            raise MachineConfigError(
                f"Profile '{profile.profile_id}' backend '{profile.backend}' does not match "
                f"'{self._backend_kind}'"
            )
        self._profiles_by_id[profile.profile_id] = profile

    def capabilities(self) -> MachineBackendCapabilities:
        """Return static capability declarations (zero I/O, projected from OpenSOL stop caps)."""
        sleep_behavior = project_sleep_behavior(_BACKEND_STOP_CAPS[self._backend_kind])
        max_ka = (
            self._default_profile.max_keep_awake_seconds
            if self._default_profile is not None
            else 3600
        )
        return MachineBackendCapabilities(
            backend_type=self._backend_kind,
            sleep_behavior=sleep_behavior,
            supported_dial_modes=_BACKEND_DIAL_MODES[self._backend_kind],
            supports_native_snapshot=False,
            supports_keep_awake=sleep_behavior != "never",
            native_idle_ttl=self._backend_kind == "e2b",
            default_idle_sleep_seconds=_BACKEND_DEFAULT_IDLE_SLEEP[self._backend_kind],
            max_keep_awake_seconds=max_ka,
        )

    def _get_opensol(self) -> Any | None:
        if not self._prefer_opensol:
            return None
        if self._opensol_resolved:
            return self._opensol_cache
        self._opensol_resolved = True
        try:
            self._opensol_cache = importlib.import_module("opensol")
        except ImportError:
            self._opensol_cache = None
        return self._opensol_cache

    def _resolve_profile(
        self,
        *,
        machine_id: str | None = None,
        profile_id: str | None = None,
        explicit: MachineBackendProfile | None = None,
    ) -> MachineBackendProfile:
        if explicit is not None:
            if explicit.backend != self._backend_kind:
                raise MachineConfigError(
                    f"Profile '{explicit.profile_id}' targets '{explicit.backend}', "
                    f"expected '{self._backend_kind}'"
                )
            return explicit
        if machine_id and machine_id in self._profiles_by_machine:
            return self._profiles_by_machine[machine_id]
        if profile_id and profile_id in self._profiles_by_id:
            return self._profiles_by_id[profile_id]
        if self._default_profile is not None:
            return self._default_profile
        return MachineBackendProfile(
            profile_id=profile_id or f"{self._backend_kind}-default",
            backend=self._backend_kind,
            control_port=0 if self._backend_kind == "local" else 8780,
        )

    def _map_opensol_error(
        self,
        exc: Exception,
        opensol_mod: Any,
        *,
        operation: str,
        machine_id: str,
    ) -> MachineError:
        if _match_error_class(exc, opensol_mod, "NotFoundError"):
            return MachineLostError(
                f"Machine '{machine_id}' ({self._backend_kind}) disappeared during "
                f"{operation}: {exc}",
                details={"machine_id": machine_id, "backend_type": self._backend_kind},
            )
        if _match_error_class(exc, opensol_mod, "InvalidArgumentError") or _match_error_class(
            exc, opensol_mod, "UnsupportedError"
        ):
            return MachineConfigError(
                f"Invalid configuration/argument for {self._backend_kind} during "
                f"{operation}: {exc}",
                details={"machine_id": machine_id, "backend_type": self._backend_kind},
            )
        return MachineUnavailableError(
            f"OpenSOL {self._backend_kind} error during {operation} for '{machine_id}': {exc}",
            details={
                "machine_id": machine_id,
                "backend_type": self._backend_kind,
                "error_type": type(exc).__name__,
            },
        )

    def _build_opensol_config(self, opensol_mod: Any, profile: MachineBackendProfile) -> Any:
        cls_name = _CONFIG_CLASS_NAMES[self._backend_kind]
        cfg_cls = getattr(opensol_mod, cls_name, None)
        if cfg_cls is None:
            raise MachineConfigError(f"OpenSOL module is missing config class '{cls_name}'")
        raw_cfg = {
            k: v
            for k, v in profile.backend_config.items()
            if k not in _VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS
        }
        try:
            return cfg_cls(**raw_cfg)
        except Exception as exc:
            raise MachineConfigError(
                f"Failed to construct opensol.{cls_name}: {exc}",
                details={"profile_id": profile.profile_id, "backend_type": self._backend_kind},
            ) from exc

    def _build_opensol_sandbox_spec(
        self,
        opensol_mod: Any,
        profile: MachineBackendProfile,
        spec: MachineCreateSpec,
    ) -> Any:
        cls_name = _SPEC_CLASS_NAMES[self._backend_kind]
        spec_cls = getattr(opensol_mod, cls_name, None)
        if spec_cls is None:
            raise MachineConfigError(f"OpenSOL module is missing spec class '{cls_name}'")
        merged = _merge_sandbox_spec(profile, spec, backend_kind=self._backend_kind)
        try:
            return spec_cls(**merged)
        except Exception as exc:
            raise MachineConfigError(
                f"Failed to construct opensol.{cls_name}: {exc}",
                details={"machine_id": spec.machine_id, "backend_type": self._backend_kind},
            ) from exc

    def _bind_opensol_sandbox(
        self,
        opensol_mod: Any,
        profile: MachineBackendProfile,
        handle: MachineHandle,
        *,
        operation: str,
    ) -> tuple[Any, Any, Any]:
        """Return ``(backend, ref, sandbox)`` for a lifecycle MachineHandle."""
        sandbox_id = self._require_sandbox_id(handle)
        cfg = self._build_opensol_config(opensol_mod, profile)
        try:
            backend = opensol_mod.AsyncBackend(cfg)
            manager = opensol_mod.AsyncSandboxManager(backend)
            ref = opensol_mod.SandboxRef(self._backend_kind, sandbox_id)
            sandbox = manager.get(ref)
            return backend, ref, sandbox
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc, opensol_mod, operation=operation, machine_id=handle.machine_id
            ) from exc

    async def _compensate_delete(self, sandbox: Any, *, machine_id: str, reason: str) -> None:
        try:
            await sandbox.delete()
        except Exception:
            logger.warning("Compensating delete (%s) failed for machine %s", reason, machine_id)

    async def _poll_opensol_running(
        self,
        sandbox: Any,
        opensol_mod: Any,
        *,
        timeout_seconds: float,
        machine_id: str,
        compensate_delete: bool,
    ) -> Any:
        try:
            async with asyncio.timeout(timeout_seconds):
                while True:
                    info = await sandbox.inspect()
                    state = str(getattr(info, "state", ""))
                    if state == "running":
                        return info
                    if state in _TERMINAL_LOST_STATES:
                        if compensate_delete:
                            await self._compensate_delete(
                                sandbox, machine_id=machine_id, reason=f"state={state}"
                            )
                            raise MachineUnavailableError(
                                f"Sandbox for machine '{machine_id}' entered terminal state "
                                f"'{state}' during startup",
                                details={"machine_id": machine_id, "state": state},
                            )
                        raise MachineLostError(
                            f"Machine '{machine_id}' entered terminal state '{state}'",
                            details={"machine_id": machine_id, "state": state},
                        )
                    await asyncio.sleep(self._readiness_poll_interval)
        except TimeoutError as exc:
            if compensate_delete:
                await self._compensate_delete(sandbox, machine_id=machine_id, reason="timeout")
            raise MachineUnavailableError(
                f"Timed out after {timeout_seconds:.1f}s waiting for machine "
                f"'{machine_id}' to reach running state",
                details={"machine_id": machine_id, "backend_type": self._backend_kind},
            ) from exc
        except MachineError:
            raise
        except Exception as exc:
            if compensate_delete:
                await self._compensate_delete(sandbox, machine_id=machine_id, reason="error")
            raise self._map_opensol_error(
                exc, opensol_mod, operation="readiness_poll", machine_id=machine_id
            ) from exc

    async def _exec_opensol_connection(
        self,
        conn: Any,
        opensol_mod: Any,
        command: Sequence[str] | str,
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: bytes,
        timeout_seconds: float | None,
        shell: bool,
        max_output_bytes: int,
        machine_id: str,
    ) -> ExecResult:
        is_shell, normalized = _normalize_command(command, shell=shell)
        try:
            if is_shell:
                assert isinstance(normalized, str)
                raw = await conn.shell(
                    normalized, cwd=cwd, env=env, stdin=stdin, timeout=timeout_seconds
                )
            else:
                assert isinstance(normalized, list)
                raw = await conn.exec(
                    normalized, cwd=cwd, env=env, stdin=stdin, timeout=timeout_seconds
                )
        except MachineError:
            raise
        except Exception as exc:
            if timeout_seconds is not None and _match_error_class(exc, opensol_mod, "TimeoutError"):
                return ExecResult(
                    exit_code=-1,
                    stdout=b"",
                    stderr=str(exc).encode("utf-8", errors="replace")[:max_output_bytes],
                    timed_out=True,
                    truncated=False,
                )
            raise self._map_opensol_error(
                exc, opensol_mod, operation="exec", machine_id=machine_id
            ) from exc
        return self._convert_opensol_exec_result(raw, max_output_bytes)

    async def _ensure_local_workspace(self, handle: MachineHandle) -> Mapping[str, str]:
        layout = self._require_local_layout(handle)
        workspace = layout["workspace_dir"]
        if not await anyio.to_thread.run_sync(os.path.isdir, workspace):
            raise MachineLostError(
                f"Local machine '{handle.machine_id}' workspace directory no longer exists",
                details={"machine_id": handle.machine_id, "workspace_dir": workspace},
            )
        return layout

    # ------------------------------------------------------------------
    # MachineBackend.create
    # ------------------------------------------------------------------

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        """Provision a new Machine instance and return a credential-free ``MachineHandle``."""
        if spec.backend_type != self._backend_kind:
            raise MachineConfigError(
                f"Spec backend_type '{spec.backend_type}' does not match '{self._backend_kind}'"
            )
        profile = self._resolve_profile(explicit=spec.profile)
        # Keep per-machine overrides strictly scoped to machine_id (never mutating _profiles_by_id).
        self._profiles_by_machine[spec.machine_id] = profile

        if self._backend_kind == "local":
            return await self._create_local(spec, profile)

        opensol_mod = self._get_opensol()
        if self._backend_kind == "ssh":
            if opensol_mod is None:
                raise MachineUnavailableError(
                    "OpenSOL SDK is required for 'ssh' backend",
                    details={"backend_type": "ssh"},
                )
            cfg = self._build_opensol_config(opensol_mod, profile)
            destination = str(
                getattr(cfg, "destination", profile.backend_config.get("destination", ""))
            )
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type="ssh",
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                profile_id=profile.profile_id,
                connection_endpoint=destination,
            )

        if opensol_mod is not None:
            return await self._create_opensol_lifecycle(opensol_mod, spec, profile)

        if self._backend_kind == "docker":
            return await self._create_docker_cli(spec, profile)

        raise MachineUnavailableError(
            f"OpenSOL SDK is not installed; remote backend '{self._backend_kind}' is unavailable",
            details={"backend_type": self._backend_kind},
        )

    async def _create_local(
        self, spec: MachineCreateSpec, profile: MachineBackendProfile
    ) -> MachineHandle:
        layout = await anyio.to_thread.run_sync(
            _create_local_layout_sync,
            profile.local_root,
            profile.oar_sessions_root,
            spec.namespace,
            spec.machine_id,
        )
        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type="local",
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            profile_id=profile.profile_id,
            local_layout=layout,
        )

    async def _create_opensol_lifecycle(
        self,
        opensol_mod: Any,
        spec: MachineCreateSpec,
        profile: MachineBackendProfile,
    ) -> MachineHandle:
        cfg = self._build_opensol_config(opensol_mod, profile)
        sandbox_spec = self._build_opensol_sandbox_spec(opensol_mod, profile, spec)
        try:
            backend = opensol_mod.AsyncBackend(cfg)
            manager = opensol_mod.AsyncSandboxManager(backend)
            sandbox = await manager.create(sandbox_spec)
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc, opensol_mod, operation="create", machine_id=spec.machine_id
            ) from exc

        try:
            if self._backend_kind == "docker":
                # OpenSOL Docker create() produces a stopped container (Design 07 §2.2).
                await sandbox.start()
            await self._poll_opensol_running(
                sandbox,
                opensol_mod,
                timeout_seconds=profile.readiness_timeout_seconds,
                machine_id=spec.machine_id,
                compensate_delete=True,
            )
        except MachineError:
            raise
        except Exception as exc:
            await self._compensate_delete(sandbox, machine_id=spec.machine_id, reason="start_error")
            raise self._map_opensol_error(
                exc, opensol_mod, operation="start", machine_id=spec.machine_id
            ) from exc

        endpoint: str | None = None
        if self._backend_kind == "openshell" and profile.backend_config.get("exposed_endpoint"):
            endpoint = str(profile.backend_config["exposed_endpoint"])
        elif self._backend_kind == "docker" and profile.backend_config.get("control_host"):
            endpoint = str(profile.backend_config["control_host"])

        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type=self._backend_kind,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            profile_id=profile.profile_id,
            sandbox_id=str(sandbox.ref.id),
            connection_endpoint=endpoint,
        )

    async def _create_docker_cli(
        self, spec: MachineCreateSpec, profile: MachineBackendProfile
    ) -> MachineHandle:
        merged = _merge_sandbox_spec(profile, spec, backend_kind="docker")
        image = merged.get("image")
        if not isinstance(image, str) or not image.strip():
            raise MachineConfigError("Docker sandbox_spec requires a non-empty 'image'")

        argv: list[str] = ["docker", "create"]
        if merged.get("name"):
            argv.extend(["--name", str(merged["name"])])
        if merged.get("working_dir"):
            argv.extend(["-w", str(merged["working_dir"])])

        labels = merged.get("labels")
        if isinstance(labels, Mapping):
            for k, v in sorted(labels.items()):
                argv.extend(["--label", f"{k}={v}"])

        env_map = merged.get("env")
        if isinstance(env_map, Mapping):
            for k, v in sorted(env_map.items()):
                argv.extend(["-e", f"{k}={v}"])

        argv.append(image)
        cmd = merged.get("command")
        if isinstance(cmd, Sequence) and not isinstance(cmd, (str, bytes)) and cmd:
            argv.extend(str(item) for item in cmd)

        create_res = await _run_subprocess_bounded(
            argv, timeout_seconds=profile.readiness_timeout_seconds
        )
        if create_res.timed_out or create_res.exit_code != 0:
            raise MachineUnavailableError(
                f"docker create failed (exit={create_res.exit_code}): "
                f"{create_res.stderr.decode('utf-8', errors='replace').strip()}"
            )
        container_id = create_res.stdout.decode("utf-8", errors="replace").strip()
        if not container_id:
            raise MachineUnavailableError("docker create returned an empty container id")

        start_res = await _run_subprocess_bounded(
            ["docker", "start", container_id],
            timeout_seconds=profile.readiness_timeout_seconds,
        )
        if start_res.timed_out or start_res.exit_code != 0:
            await _run_subprocess_bounded(
                ["docker", "rm", "-f", container_id], timeout_seconds=10.0
            )
            raise MachineUnavailableError(
                f"docker start failed (exit={start_res.exit_code}): "
                f"{start_res.stderr.decode('utf-8', errors='replace').strip()}"
            )

        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type="docker",
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            profile_id=profile.profile_id,
            sandbox_id=container_id,
            connection_endpoint=(
                str(profile.backend_config["control_host"])
                if profile.backend_config.get("control_host")
                else None
            ),
        )

    # ------------------------------------------------------------------
    # MachineBackend.inspect
    # ------------------------------------------------------------------

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        """Query factual backend-reported runtime state (raises ``MachineLostError`` if gone)."""
        self._assert_handle_backend(handle)
        if self._backend_kind == "local":
            layout = await self._ensure_local_workspace(handle)
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type="local",
                state="running",
                metadata=dict(layout),
            )

        profile = self._resolve_profile(machine_id=handle.machine_id, profile_id=handle.profile_id)
        opensol_mod = self._get_opensol()

        if self._backend_kind == "ssh":
            if opensol_mod is None:
                raise MachineUnavailableError("OpenSOL SDK is required for 'ssh' backend")
            cfg = self._build_opensol_config(opensol_mod, profile)
            try:
                backend = opensol_mod.AsyncBackend(cfg)
                conn = opensol_mod.AsyncConnection(backend)
                res = await conn.exec(
                    ["true"], timeout=min(10.0, profile.readiness_timeout_seconds)
                )
                if not getattr(res, "success", getattr(res, "exit_code", 1) == 0):
                    raise MachineUnavailableError(
                        f"SSH reachability probe failed for machine '{handle.machine_id}'"
                    )
            except MachineError:
                raise
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="inspect", machine_id=handle.machine_id
                ) from exc
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type="ssh",
                state="running",
                metadata={"endpoint": handle.connection_endpoint or ""},
            )

        if opensol_mod is not None:
            _, ref, sandbox = self._bind_opensol_sandbox(
                opensol_mod, profile, handle, operation="inspect"
            )
            try:
                info = await sandbox.inspect()
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="inspect", machine_id=handle.machine_id
                ) from exc
            state = str(getattr(info, "state", "unknown"))
            if state in _TERMINAL_LOST_STATES:
                raise MachineLostError(
                    f"Machine '{handle.machine_id}' ({self._backend_kind}) is in terminal "
                    f"state '{state}'",
                    details={"machine_id": handle.machine_id, "state": state},
                )
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type=self._backend_kind,
                state=state,
                metadata={
                    "sandbox_id": str(ref.id),
                    "native_state": str(getattr(info, "native_state", "")),
                    "labels": dict(getattr(info, "labels", {}) or {}),
                },
            )

        if self._backend_kind == "docker":
            return await self._inspect_docker_cli(handle)

        raise MachineUnavailableError(
            f"OpenSOL SDK is not installed; backend '{self._backend_kind}' is unavailable"
        )

    async def _inspect_docker_cli(self, handle: MachineHandle) -> MachineInspectResult:
        container_id = self._require_sandbox_id(handle)
        res = await _run_subprocess_bounded(
            ["docker", "inspect", "--format", "{{json .}}", container_id],
            timeout_seconds=15.0,
        )
        if res.exit_code != 0:
            err_text = res.stderr.decode("utf-8", errors="replace").strip()
            if _is_docker_not_found(err_text):
                raise MachineLostError(
                    f"Docker container '{container_id}' for machine '{handle.machine_id}' "
                    "not found",
                    details={"machine_id": handle.machine_id, "sandbox_id": container_id},
                )
            raise MachineUnavailableError(f"docker inspect failed: {err_text}")

        try:
            doc = json.loads(res.stdout.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise MachineUnavailableError(f"Malformed docker inspect output: {exc}") from exc

        state_obj = doc.get("State") or {}
        raw_status = str(state_obj.get("Status") or "unknown").lower()
        if raw_status == "dead":
            raise MachineLostError(
                f"Docker container '{container_id}' entered terminal dead state",
                details={"machine_id": handle.machine_id, "state": raw_status},
            )
        if raw_status == "running":
            normalized_state = "running"
        elif raw_status in ("exited", "created", "paused"):
            normalized_state = "stopped"
        else:
            normalized_state = raw_status

        net = doc.get("NetworkSettings") or {}
        ip_address = net.get("IPAddress") or ""
        if not ip_address and isinstance(net.get("Networks"), dict):
            for net_info in net["Networks"].values():
                if isinstance(net_info, dict) and net_info.get("IPAddress"):
                    ip_address = str(net_info["IPAddress"])
                    break

        return MachineInspectResult(
            machine_id=handle.machine_id,
            backend_type="docker",
            state=normalized_state,
            metadata={
                "sandbox_id": container_id,
                "native_state": raw_status,
                "ip_address": ip_address,
            },
        )

    # ------------------------------------------------------------------
    # MachineBackend.exec
    # ------------------------------------------------------------------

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
        """Execute a command with bounded output, transparently starting stopped sandboxes."""
        self._assert_handle_backend(handle)
        if max_output_bytes <= 0:
            raise MachineConfigError("max_output_bytes must be positive")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise MachineConfigError("timeout_seconds must be positive when provided")

        profile = self._resolve_profile(machine_id=handle.machine_id, profile_id=handle.profile_id)
        opensol_mod = self._get_opensol()

        if self._backend_kind == "local":
            return await self._exec_local(
                handle,
                command,
                cwd=cwd,
                env=env,
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                shell=shell,
                max_output_bytes=max_output_bytes,
                opensol_mod=opensol_mod,
            )

        if opensol_mod is not None:
            return await self._exec_opensol(
                opensol_mod,
                profile,
                handle,
                command,
                cwd=cwd,
                env=env,
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                shell=shell,
                max_output_bytes=max_output_bytes,
            )

        if self._backend_kind == "docker":
            return await self._exec_docker_cli(
                handle,
                command,
                cwd=cwd,
                env=env,
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                shell=shell,
                max_output_bytes=max_output_bytes,
            )

        raise MachineUnavailableError(
            f"OpenSOL SDK is not installed; backend '{self._backend_kind}' is unavailable"
        )

    async def _exec_local(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None,
        env: Mapping[str, str] | None,
        stdin: bytes,
        timeout_seconds: float | None,
        shell: bool,
        max_output_bytes: int,
        opensol_mod: Any | None,
    ) -> ExecResult:
        layout = await self._ensure_local_workspace(handle)
        effective_cwd = cwd or layout["workspace_dir"]
        effective_env: dict[str, str] = {}
        for var in _SAFE_LOCAL_ENV_VARS:
            if var in os.environ:
                effective_env[var] = os.environ[var]
        effective_env["HOME"] = layout["home_dir"]
        if env is not None:
            effective_env.update(env)

        if opensol_mod is not None:
            try:
                conn = opensol_mod.AsyncConnection(opensol_mod.LocalConfig())
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="exec", machine_id=handle.machine_id
                ) from exc
            return await self._exec_opensol_connection(
                conn,
                opensol_mod,
                command,
                cwd=effective_cwd,
                env=effective_env,
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                shell=shell,
                max_output_bytes=max_output_bytes,
                machine_id=handle.machine_id,
            )

        is_shell, normalized = _normalize_command(command, shell=shell)
        if is_shell:
            assert isinstance(normalized, str)
            argv: list[str] = ["/bin/sh", "-c", normalized]
        else:
            assert isinstance(normalized, list)
            argv = normalized

        return await _run_subprocess_bounded(
            argv,
            cwd=effective_cwd,
            env=effective_env,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
        )

    async def _exec_opensol(
        self,
        opensol_mod: Any,
        profile: MachineBackendProfile,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None,
        env: Mapping[str, str] | None,
        stdin: bytes,
        timeout_seconds: float | None,
        shell: bool,
        max_output_bytes: int,
    ) -> ExecResult:
        ref: Any | None = None
        if self._backend_kind in _LIFECYCLE_BACKENDS:
            backend, ref, sandbox = self._bind_opensol_sandbox(
                opensol_mod, profile, handle, operation="exec"
            )
            try:
                info = await sandbox.inspect()
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="inspect", machine_id=handle.machine_id
                ) from exc
            state = str(getattr(info, "state", "unknown"))
            if state in _TERMINAL_LOST_STATES:
                raise MachineLostError(
                    f"Machine '{handle.machine_id}' entered terminal state '{state}'",
                    details={"machine_id": handle.machine_id, "state": state},
                )
            if state == "stopped":
                await self._start_with_conflict_retry(
                    sandbox, opensol_mod, profile, machine_id=handle.machine_id
                )
        else:
            cfg = self._build_opensol_config(opensol_mod, profile)
            try:
                backend = opensol_mod.AsyncBackend(cfg)
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="exec", machine_id=handle.machine_id
                ) from exc

        try:
            sandboxd_cfg_raw = profile.backend_config.get("sandboxd_config")
            if (
                self._backend_kind == "agent-sandbox"
                and isinstance(sandboxd_cfg_raw, Mapping)
                and hasattr(opensol_mod, "SandboxdConfig")
            ):
                conn_source = opensol_mod.SandboxdConfig(**dict(sandboxd_cfg_raw))
                conn = opensol_mod.AsyncConnection(conn_source)
            elif ref is not None:
                conn = opensol_mod.AsyncConnection(backend, target=ref)
            else:
                conn = opensol_mod.AsyncConnection(backend)
        except Exception as exc:
            raise self._map_opensol_error(
                exc, opensol_mod, operation="exec", machine_id=handle.machine_id
            ) from exc

        env_dict = dict(env) if env is not None else None
        return await self._exec_opensol_connection(
            conn,
            opensol_mod,
            command,
            cwd=cwd,
            env=env_dict,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            shell=shell,
            max_output_bytes=max_output_bytes,
            machine_id=handle.machine_id,
        )

    async def _start_with_conflict_retry(
        self,
        sandbox: Any,
        opensol_mod: Any,
        profile: MachineBackendProfile,
        *,
        machine_id: str,
    ) -> None:
        # Retry once on ConflictError race with Generalized Worker Idle Stopper (Design 07 §2.2).
        for attempt in range(2):
            try:
                await sandbox.start()
                break
            except Exception as exc:
                if attempt == 0 and _match_error_class(exc, opensol_mod, "ConflictError"):
                    await asyncio.sleep(self._readiness_poll_interval)
                    continue
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="start", machine_id=machine_id
                ) from exc
        await self._poll_opensol_running(
            sandbox,
            opensol_mod,
            timeout_seconds=profile.readiness_timeout_seconds,
            machine_id=machine_id,
            compensate_delete=False,
        )

    def _convert_opensol_exec_result(self, raw: Any, max_output_bytes: int) -> ExecResult:
        raw_stdout = bytes(getattr(raw, "stdout", b"") or b"")
        raw_stderr = bytes(getattr(raw, "stderr", b"") or b"")
        stdout, out_trunc = _truncate_bytes(raw_stdout, max_output_bytes)
        stderr, err_trunc = _truncate_bytes(raw_stderr, max_output_bytes)
        exit_code = getattr(raw, "exit_code", None)
        if exit_code is None:
            exit_obj = getattr(raw, "exit", None)
            exit_code = getattr(exit_obj, "code", None) if exit_obj is not None else None
        if exit_code is None:
            sig = getattr(raw, "signal", None)
            exit_code = -int(sig) if sig is not None else -1
        return ExecResult(
            exit_code=int(exit_code),
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            truncated=out_trunc or err_trunc,
        )

    async def _exec_docker_cli(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None,
        env: Mapping[str, str] | None,
        stdin: bytes,
        timeout_seconds: float | None,
        shell: bool,
        max_output_bytes: int,
    ) -> ExecResult:
        container_id = self._require_sandbox_id(handle)
        inspected = await self._inspect_docker_cli(handle)
        if inspected.state == "stopped":
            start_res = await _run_subprocess_bounded(
                ["docker", "start", container_id], timeout_seconds=30.0
            )
            if start_res.exit_code != 0:
                raise MachineUnavailableError(
                    f"Failed to start stopped Docker container '{container_id}': "
                    f"{start_res.stderr.decode('utf-8', errors='replace').strip()}"
                )

        argv: list[str] = ["docker", "exec", "-i"]
        if cwd:
            argv.extend(["-w", cwd])
        if env:
            for k, v in sorted(env.items()):
                argv.extend(["-e", f"{k}={v}"])
        argv.append(container_id)
        is_shell, normalized = _normalize_command(command, shell=shell)
        if is_shell:
            assert isinstance(normalized, str)
            argv.extend(["/bin/sh", "-c", normalized])
        else:
            assert isinstance(normalized, list)
            argv.extend(normalized)

        return await _run_subprocess_bounded(
            argv,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
        )

    # ------------------------------------------------------------------
    # MachineBackend.keep_alive & Idle Stopper helper
    # ------------------------------------------------------------------

    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Validate reachability and extend provider inactivity TTL (E2B Gap G1)."""
        self._assert_handle_backend(handle)
        await self.inspect(handle)

        if self._backend_kind != "e2b":
            return

        opensol_mod = self._get_opensol()
        assert opensol_mod is not None
        profile = self._resolve_profile(machine_id=handle.machine_id, profile_id=handle.profile_id)
        _, _, sandbox = self._bind_opensol_sandbox(
            opensol_mod, profile, handle, operation="keep_alive"
        )
        try:
            set_timeout = getattr(sandbox, "set_timeout", None)
            if callable(set_timeout):
                await set_timeout(ttl_seconds if ttl_seconds and ttl_seconds > 0 else 300)
            else:
                # Interim Design 07 Gap G1 refresh: connect/start resets E2B native TTL.
                await sandbox.start()
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc, opensol_mod, operation="keep_alive", machine_id=handle.machine_id
            ) from exc

    async def stop_idle(self, handle: MachineHandle) -> bool:
        """Stop an idle ephemeral sandbox (Generalized Worker Idle Stopper; Design 07 §2.3).

        Returns ``True`` when a stop operation was issued, or ``False`` for backends
        that do not use Worker-driven idle stopping (``local``, ``ssh``, ``e2b``).
        """
        self._assert_handle_backend(handle)
        caps = self.capabilities()
        if caps.sleep_behavior != "ephemeral" or caps.native_idle_ttl:
            return False

        sandbox_id = self._require_sandbox_id(handle)
        opensol_mod = self._get_opensol()
        if opensol_mod is not None:
            profile = self._resolve_profile(
                machine_id=handle.machine_id, profile_id=handle.profile_id
            )
            _, _, sandbox = self._bind_opensol_sandbox(
                opensol_mod, profile, handle, operation="stop_idle"
            )
            try:
                await sandbox.stop()
            except Exception as exc:
                raise self._map_opensol_error(
                    exc, opensol_mod, operation="stop_idle", machine_id=handle.machine_id
                ) from exc
            return True

        if self._backend_kind == "docker":
            res = await _run_subprocess_bounded(
                ["docker", "stop", sandbox_id], timeout_seconds=30.0
            )
            if res.exit_code != 0:
                err_text = res.stderr.decode("utf-8", errors="replace").strip()
                if _is_docker_not_found(err_text):
                    raise MachineLostError(
                        f"Docker container '{sandbox_id}' disappeared before idle stop"
                    )
                raise MachineUnavailableError(f"docker stop failed: {err_text}")
            return True

        raise MachineUnavailableError(
            f"OpenSOL SDK is not installed; cannot stop_idle on '{self._backend_kind}'"
        )

    # ------------------------------------------------------------------
    # MachineBackend.get_control_endpoint (Tier 2 voltagent-transportd)
    # ------------------------------------------------------------------

    async def get_control_endpoint(
        self,
        handle: MachineHandle,
        *,
        dial_mode: TransportDialMode | None = None,
    ) -> ControlEndpoint:
        """Resolve (or lazily bootstrap for ``local_uds``) the ``transportd`` endpoint."""
        self._assert_handle_backend(handle)
        profile = self._resolve_profile(machine_id=handle.machine_id, profile_id=handle.profile_id)
        mode: TransportDialMode = (
            dial_mode if dial_mode is not None else profile.transport_dial_mode
        )

        supported = self.capabilities().supported_dial_modes
        if mode == "none" or mode not in supported:
            raise MachineConfigError(
                f"Transport dial mode '{mode}' is not enabled/supported for backend "
                f"'{self._backend_kind}' (supported: {supported})",
                details={"backend_type": self._backend_kind, "dial_mode": mode},
            )

        if mode == "local_uds":
            return await self._ensure_local_transportd(handle, profile)

        control_token = profile.control_token
        if not control_token:
            raise MachineConfigError(
                f"Profile '{profile.profile_id}' must provide an ephemeral control_token "
                f"for dial_mode '{mode}'"
            )

        if mode == "docker_net":
            host = handle.connection_endpoint or str(
                profile.backend_config.get("control_host") or ""
            )
            if not host:
                inspected = await self.inspect(handle)
                host = str(inspected.metadata.get("ip_address") or "")
            if not host:
                raise MachineConfigError(
                    f"Cannot derive docker_net control endpoint for machine '{handle.machine_id}': "
                    "no container IP or control_host available"
                )
            control_url = (
                host.rstrip("/")
                if host.startswith(("http://", "https://"))
                else f"http://{host}:{profile.control_port}"
            )
            return ControlEndpoint(
                control_url=control_url,
                control_token=control_token,
                dial_mode="docker_net",
            )

        if mode == "e2b_port":
            sandbox_id = self._require_sandbox_id(handle)
            sandbox_domain = str(
                profile.backend_config.get("sandbox_domain") or "e2b.app"
            ).strip(".")
            control_url = f"https://{profile.control_port}-{sandbox_id}.{sandbox_domain}"
            extra_headers: dict[str, str] = {}
            e2b_access_token = profile.backend_config.get("e2b_access_token")
            if isinstance(e2b_access_token, str) and e2b_access_token:
                extra_headers["e2b-traffic-access-token"] = e2b_access_token
            return ControlEndpoint(
                control_url=control_url,
                control_token=control_token,
                dial_mode="e2b_port",
                extra_headers=extra_headers,
            )

        if mode == "openshell_expose":
            exposed = handle.connection_endpoint or str(
                profile.backend_config.get("exposed_endpoint") or ""
            )
            if not exposed:
                raise MachineConfigError(
                    "openshell_expose requires an exposed_endpoint URL for machine "
                    f"'{handle.machine_id}'"
                )
            control_url = (
                exposed.rstrip("/")
                if exposed.startswith(("http://", "https://"))
                else f"https://{exposed}:{profile.control_port}"
            )
            return ControlEndpoint(
                control_url=control_url,
                control_token=control_token,
                dial_mode="openshell_expose",
            )

        if mode == "k8s_service":
            if handle.connection_endpoint and handle.connection_endpoint.startswith(
                ("http://", "https://")
            ):
                control_url = handle.connection_endpoint.rstrip("/")
            else:
                cr_name = handle.sandbox_id or handle.machine_id
                k8s_ns = str(profile.backend_config.get("namespace") or "default")
                scheme = "https" if profile.backend_config.get("control_tls") else "http"
                control_url = (
                    f"{scheme}://{cr_name}.{k8s_ns}.svc.cluster.local:{profile.control_port}"
                )
            return ControlEndpoint(
                control_url=control_url,
                control_token=control_token,
                dial_mode="k8s_service",
            )

        if mode == "ssh_forward":
            bind_host = str(profile.backend_config.get("forward_bind_host") or "127.0.0.1")
            local_port = int(
                profile.backend_config.get("forward_local_port") or profile.control_port
            )
            return ControlEndpoint(
                control_url=f"http://{bind_host}:{local_port}",
                control_token=control_token,
                dial_mode="ssh_forward",
            )

        raise MachineConfigError(f"Unhandled transport dial mode: {mode!r}")

    async def _ensure_local_transportd(
        self,
        handle: MachineHandle,
        profile: MachineBackendProfile,
    ) -> ControlEndpoint:
        layout = await self._ensure_local_workspace(handle)
        workspace_dir = layout["workspace_dir"]
        runtime_dir = layout["runtime_dir"]
        oar_sessions_root = profile.oar_sessions_root or layout.get("oar_sessions_root") or ""

        if not oar_sessions_root:
            raise MachineConfigError(
                "local_uds transportd bootstrap requires oar_sessions_root outside $HOME"
            )
        if _is_inside_home(oar_sessions_root):
            raise MachineConfigError(
                f"oar_sessions_root '{oar_sessions_root}' must resolve strictly outside $HOME"
            )

        async with self._transportd_lock:
            existing = self._transportd_procs.get(handle.machine_id)
            if existing is not None and existing.proc.returncode is None:
                return existing.endpoint

            used_ports = {
                item.port
                for item in self._transportd_procs.values()
                if item.proc.returncode is None
            }
            if profile.control_port > 0:
                if profile.control_port in used_ports:
                    raise MachineUnavailableError(
                        f"Requested local_uds control_port {profile.control_port} is already "
                        "assigned to another managed machine daemon instance",
                        details={"control_port": profile.control_port},
                    )
                await anyio.to_thread.run_sync(
                    _assert_loopback_port_available, profile.control_port
                )
                ctrl_port = profile.control_port
            else:
                ctrl_port = await anyio.to_thread.run_sync(_allocate_loopback_port)

            control_token = profile.control_token or secrets.token_hex(32)
            proxy_uds, stderr_log = await anyio.to_thread.run_sync(
                _prepare_transportd_dirs_sync, runtime_dir, oar_sessions_root
            )

            cmd = [
                profile.transportd_binary,
                *profile.transportd_args,
                "--control-listen",
                f"127.0.0.1:{ctrl_port}",
                "--control-token",
                control_token,
                "--proxy-listen",
                "127.0.0.1:0",
                "--proxy-uds",
                proxy_uds,
                "--runtime-dir",
                runtime_dir,
                "--files-root",
                workspace_dir,
                "--files-mode",
                profile.files_mode,
                "--oar-sessions-root",
                oar_sessions_root,
                "--oar-runner-cmd",
                profile.oar_runner_cmd,
                f"--oar-landlock={'true' if profile.oar_landlock else 'false'}",
            ]
            # Redirect stdout -> DEVNULL and stderr -> log file closed immediately in
            # parent so long-running Go daemon logs can never fill an unread pipe buffer.
            stderr_fd = await anyio.to_thread.run_sync(
                os.open, stderr_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
            )
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=stderr_fd,
                    start_new_session=True,
                )
            except OSError as exc:
                raise MachineUnavailableError(
                    f"Failed to launch machine daemon ({profile.transportd_binary!r}): {exc}"
                ) from exc
            finally:
                os.close(stderr_fd)

            control_url = f"http://127.0.0.1:{ctrl_port}"
            endpoint = ControlEndpoint(
                control_url=control_url,
                control_token=control_token,
                dial_mode="local_uds",
                proxy_uds=proxy_uds,
            )
            try:
                await self._wait_transportd_healthy(
                    proc,
                    endpoint,
                    stderr_log=stderr_log,
                    timeout_seconds=profile.readiness_timeout_seconds,
                )
            except Exception:
                await _terminate_process_group(proc)
                raise

            self._transportd_procs[handle.machine_id] = _ManagedTransportd(
                proc=proc, endpoint=endpoint, port=ctrl_port
            )
            return endpoint

    async def _wait_transportd_healthy(
        self,
        proc: asyncio.subprocess.Process,
        endpoint: ControlEndpoint,
        *,
        stderr_log: str,
        timeout_seconds: float,
    ) -> None:
        deadline = time.monotonic() + max(0.5, timeout_seconds)
        async with TransportdControlClient(endpoint, timeout_seconds=2.0) as td:
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    detail = await anyio.to_thread.run_sync(_read_stderr_tail_sync, stderr_log)
                    raise MachineUnavailableError(
                        f"voltagent-transportd exited early (code={proc.returncode}): {detail}"
                    )
                if await td.healthz():
                    # Verify authenticated control-plane ownership using our own token so we
                    # can never attach to a foreign transportd bound to the same port.
                    try:
                        await td.list_files(".")
                    except Exception as exc:
                        if proc.returncode is not None:
                            detail = await anyio.to_thread.run_sync(
                                _read_stderr_tail_sync, stderr_log
                            )
                            raise MachineUnavailableError(
                                f"voltagent-transportd exited early (code={proc.returncode}): "
                                f"{detail}"
                            ) from exc
                        raise MachineUnavailableError(
                            f"Control endpoint at {endpoint.control_url} rejected our "
                            f"control_token (possible foreign daemon on port): {exc}"
                        ) from exc
                    if proc.returncode is not None:
                        detail = await anyio.to_thread.run_sync(_read_stderr_tail_sync, stderr_log)
                        raise MachineUnavailableError(
                            f"voltagent-transportd exited during startup verification "
                            f"(code={proc.returncode}): {detail}"
                        )
                    return
                await asyncio.sleep(0.05)

        detail = await anyio.to_thread.run_sync(_read_stderr_tail_sync, stderr_log)
        raise MachineUnavailableError(
            f"Timed out waiting for voltagent-transportd /healthz at {endpoint.control_url}: "
            f"{detail}"
        )

    # ------------------------------------------------------------------
    # MachineBackend.destroy & aclose
    # ------------------------------------------------------------------

    async def destroy(self, handle: MachineHandle) -> None:
        """Idempotently stop any local transportd, destroy the Machine, and confirm removal."""
        self._assert_handle_backend(handle)
        await self._stop_managed_transportd(handle.machine_id)

        profile = self._resolve_profile(machine_id=handle.machine_id, profile_id=handle.profile_id)
        try:
            if self._backend_kind == "local":
                if handle.local_layout:
                    await anyio.to_thread.run_sync(_remove_local_dirs_sync, handle.local_layout)
                return

            if self._backend_kind == "ssh":
                return

            opensol_mod = self._get_opensol()
            if opensol_mod is not None and handle.sandbox_id:
                _, _, sandbox = self._bind_opensol_sandbox(
                    opensol_mod, profile, handle, operation="destroy"
                )
                try:
                    await sandbox.delete()
                except Exception as exc:
                    if _match_error_class(exc, opensol_mod, "NotFoundError"):
                        return
                    raise self._map_opensol_error(
                        exc, opensol_mod, operation="destroy", machine_id=handle.machine_id
                    ) from exc

                # Confirm physical disappearance via bounded inspect() -> NotFoundError polling
                # (Design 07 §2.2).
                try:
                    async with asyncio.timeout(profile.readiness_timeout_seconds):
                        while True:
                            try:
                                await sandbox.inspect()
                            except Exception as exc:
                                if _match_error_class(exc, opensol_mod, "NotFoundError"):
                                    return
                                raise self._map_opensol_error(
                                    exc,
                                    opensol_mod,
                                    operation="destroy_confirm",
                                    machine_id=handle.machine_id,
                                ) from exc
                            await asyncio.sleep(self._readiness_poll_interval)
                except TimeoutError as exc:
                    raise MachineUnavailableError(
                        f"Timed out confirming deletion of machine '{handle.machine_id}'",
                        details={"machine_id": handle.machine_id},
                    ) from exc

            if self._backend_kind == "docker" and handle.sandbox_id:
                res = await _run_subprocess_bounded(
                    ["docker", "rm", "-f", handle.sandbox_id], timeout_seconds=30.0
                )
                if res.exit_code != 0:
                    err_text = res.stderr.decode("utf-8", errors="replace").strip()
                    if not _is_docker_not_found(err_text):
                        raise MachineUnavailableError(
                            f"docker rm -f failed for '{handle.sandbox_id}': {err_text}"
                        )
        finally:
            self._profiles_by_machine.pop(handle.machine_id, None)

    async def _stop_managed_transportd(self, machine_id: str) -> None:
        async with self._transportd_lock:
            managed = self._transportd_procs.pop(machine_id, None)
        if managed is not None:
            await _terminate_process_group(managed.proc, grace=5.0)

    async def aclose(self) -> None:
        """Stop all locally managed ``voltagent-transportd`` subprocesses."""
        async with self._transportd_lock:
            items = list(self._transportd_procs.values())
            self._transportd_procs.clear()
        for managed in items:
            await _terminate_process_group(managed.proc, grace=5.0)

    # ------------------------------------------------------------------
    # Handle Validation Helpers
    # ------------------------------------------------------------------

    def _assert_handle_backend(self, handle: MachineHandle) -> None:
        if handle.backend_type != self._backend_kind:
            raise MachineConfigError(
                f"Handle backend_type '{handle.backend_type}' does not match '{self._backend_kind}'"
            )

    def _require_sandbox_id(self, handle: MachineHandle) -> str:
        if not handle.sandbox_id:
            raise MachineConfigError(
                f"MachineHandle '{handle.machine_id}' ({self._backend_kind}) is missing sandbox_id"
            )
        return handle.sandbox_id

    def _require_local_layout(self, handle: MachineHandle) -> Mapping[str, str]:
        if not handle.local_layout or "workspace_dir" not in handle.local_layout:
            raise MachineConfigError(
                f"Local MachineHandle '{handle.machine_id}' is missing local_layout"
            )
        return handle.local_layout


__all__ = ["OpenSolMachineBackend"]
