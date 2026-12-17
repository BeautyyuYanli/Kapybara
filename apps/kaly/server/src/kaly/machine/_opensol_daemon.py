"""Internal Tier-2 guest daemon supervision, local layout, and SSH-forward helpers.

Extracted from ``opensol_runtime.py`` so local daemon management, hardened
``ssh_forward`` tunneling (with option-injection validation and continuous
bounded stderr draining), and the shared ``/healthz`` + ``/v1/capabilities``
readiness handshake live in one cohesive module.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import tempfile
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import httpx

from .backend import (
    ControlEndpoint,
    DaemonDialConfig,
    MachineBackendProfile,
    MachineConfigError,
    MachineHandle,
    MachineUnavailableError,
)
from .daemon_client import DaemonCapabilities, MachineDaemonClient

_SAFE_LOCAL_ENV_VARS: tuple[str, ...] = ("PATH", "LANG", "TERM")
_MAX_SSH_STDERR_BYTES = 16 * 1024
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_HOST_PORT_PATH_RE = re.compile(r"^[A-Za-z0-9.-]+:[0-9]+(?:/.*)?$")
_BRACKETED_IPV6_PORT_RE = re.compile(r"^\[[^\]]+\]:[0-9]+(?:/.*)?$")
_BRACKETED_IPV6_ONLY_RE = re.compile(r"^\[[^\]]+\]$")


def _has_ascii_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_bare_ipv6(value: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(value), ipaddress.IPv6Address)
    except ValueError:
        return False


def sanitize_content_disposition_filename(name: str) -> str:
    """Sanitize a filename for safe inclusion inside a quoted Content-Disposition header."""
    cleaned = name.replace("\r", "").replace("\n", "").replace("\\", "_").replace('"', "_")
    return cleaned or "download.bin"


def validate_path_segment(value: str, field_name: str) -> str:
    if not value or value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise MachineConfigError(f"Invalid {field_name} path segment: {value!r}")
    return value


def is_inside_home(path_str: str) -> bool:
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


def allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def assert_loopback_port_available(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise MachineUnavailableError(
                f"Requested local_uds control port {port} on 127.0.0.1 is already in use: {exc}",
                details={"port": port},
            ) from exc


def create_local_layout_sync(
    local_root: str | None,
    oar_sessions_root: str | None,
    namespace: str,
    machine_id: str,
) -> dict[str, str]:
    ns = validate_path_segment(namespace, "namespace")
    mid = validate_path_segment(machine_id, "machine_id")
    base_root = Path(local_root or Path(tempfile.gettempdir()) / "kaly-machines").resolve()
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
        if not is_inside_home(str(candidate)):
            layout["oar_sessions_root"] = str(candidate)
        else:
            fallback = (
                Path(tempfile.gettempdir()).resolve() / "kaly-harness-sessions" / ns / mid
            )
            layout["oar_sessions_root"] = str(fallback)
            layout["oar_sessions_owned"] = "true"

    return layout


def prepare_daemon_dirs_sync(
    runtime_dir: str, oar_sessions_root: str | None
) -> tuple[str, str]:
    runtime_path = Path(runtime_dir)
    runtime_path.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime_path, 0o700)
    if oar_sessions_root:
        Path(oar_sessions_root).mkdir(parents=True, exist_ok=True)
    proxy_uds = str(runtime_path / "proxy.sock")
    stderr_log = str(runtime_path / "daemon.stderr.log")
    return proxy_uds, stderr_log


def read_stderr_tail_sync(log_path: str, max_bytes: int = 8192) -> str:
    try:
        data = Path(log_path).read_bytes()
    except OSError:
        return ""
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", errors="replace").strip()


def remove_local_dirs_sync(layout: Mapping[str, str]) -> None:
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


async def terminate_process_group(
    proc: asyncio.subprocess.Process,
    *,
    grace: float = 1.0,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> None:
    def _force_kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    try:
        if proc.returncode is None:
            signaled = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                signaled = False
            except PermissionError:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
            if signaled:
                try:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=grace)
                    except TimeoutError:
                        _force_kill_group()
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.CancelledError:
                    _force_kill_group()
                    transport = getattr(proc, "_transport", None)
                    if transport is not None:
                        with contextlib.suppress(Exception):
                            transport.close()
                    raise
    finally:
        if stderr_task is not None and not stderr_task.done():
            cur = asyncio.current_task()
            cancelling_before = cur.cancelling() if cur is not None else 0
            stderr_task.cancel()
            try:
                await stderr_task
            except asyncio.CancelledError:
                if not stderr_task.cancelled() or (
                    cur is not None and cur.cancelling() > cancelling_before
                ):
                    raise
            except Exception:
                pass


async def _drain_bounded_stderr(
    stream: asyncio.StreamReader | None,
    *,
    max_bytes: int = _MAX_SSH_STDERR_BYTES,
    buf: bytearray | None = None,
) -> bytes:
    """Continuously drain a child process stderr pipe, retaining the last ``max_bytes``."""
    target = buf if buf is not None else bytearray()
    if stream is None:
        return bytes(target)
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        target.extend(chunk)
        if len(target) > max_bytes:
            del target[:-max_bytes]
    return bytes(target)


def _validate_ssh_destination(destination: str, *, machine_id: str) -> str:
    cleaned = destination.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        raise MachineConfigError(
            f"Invalid ssh_forward destination {destination!r} for machine '{machine_id}'",
            details={"machine_id": machine_id, "dial_mode": "ssh_forward"},
        )
    return cleaned


def endpoint_dial_fingerprint(endpoint: ControlEndpoint) -> str:
    """Hash stripped endpoint URL, Bearer token, headers, host_override, tls_ca, and dial_mode."""
    material = {
        "control_url": endpoint.control_url.strip().rstrip("/"),
        "control_token_sha256": hashlib.sha256(
            endpoint.control_token.encode("utf-8")
        ).hexdigest(),
        "dial_mode": endpoint.dial_mode,
        "proxy_uds": endpoint.proxy_uds,
        "extra_headers": sorted(endpoint.extra_headers.items()),
        "host_override": endpoint.host_override,
        "tls_ca_sha256": (
            hashlib.sha256(endpoint.tls_ca.encode("utf-8")).hexdigest()
            if endpoint.tls_ca is not None
            else None
        ),
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass
class ManagedDaemon:
    proc: asyncio.subprocess.Process
    endpoint: ControlEndpoint
    port: int
    capabilities: DaemonCapabilities | None = None
    dial_signature: tuple[Any, ...] = ()


@dataclass
class ManagedSshForward:
    proc: asyncio.subprocess.Process
    endpoint: ControlEndpoint
    port: int
    stderr_task: asyncio.Task[bytes] | None = None
    capabilities: DaemonCapabilities | None = None
    dial_signature: tuple[Any, ...] = ()


async def wait_for_daemon_ready(
    *,
    proc: asyncio.subprocess.Process,
    endpoint: ControlEndpoint,
    timeout_seconds: float,
    machine_id: str,
    label: str,
    read_stderr: Callable[[], Awaitable[str]],
    http_client: httpx.AsyncClient | None = None,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> DaemonCapabilities:
    """Shared readiness & Bearer ``/v1/capabilities`` handshake loop for managed daemons."""
    deadline = time.monotonic() + max(0.5, timeout_seconds)
    terminated = False

    async def _terminate_once() -> None:
        nonlocal terminated
        if not terminated:
            terminated = True
            await terminate_process_group(proc, stderr_task=stderr_task)

    try:
        async with MachineDaemonClient(endpoint, client=http_client, timeout_seconds=2.0) as client:
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    detail = await read_stderr()
                    await _terminate_once()
                    raise MachineUnavailableError(
                        f"{label} exited prematurely (code={proc.returncode}): {detail}",
                        details={"machine_id": machine_id, "returncode": proc.returncode},
                    )
                if await client.healthz():
                    try:
                        return await client.get_capabilities()
                    except Exception as exc:
                        await _terminate_once()
                        raise MachineUnavailableError(
                            f"{label} failed Bearer /v1/capabilities handshake: {exc}",
                            details={"machine_id": machine_id},
                        ) from exc
                await asyncio.sleep(0.05)

        await _terminate_once()
        detail = await read_stderr()
        raise MachineUnavailableError(
            f"Timed out waiting for {label} on {endpoint.control_url}"
            + (f": {detail}" if detail else ""),
            details={"machine_id": machine_id},
        )
    except BaseException:
        await _terminate_once()
        raise


def format_endpoint_template(dial: DaemonDialConfig, handle: MachineHandle) -> str:
    """Render ``direct_http`` endpoint URL, mapping template syntax/key errors to config error."""
    raw_tmpl = dial.endpoint_template
    if raw_tmpl is not None:
        if _has_ascii_control(raw_tmpl) or not raw_tmpl.strip():
            raise MachineConfigError(
                f"direct_http daemon_dial.endpoint_template is blank or contains control "
                f"characters for machine '{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            )
        tmpl: str | None = raw_tmpl.strip()
    else:
        tmpl = None

    raw_conn_orig = (
        handle.connection_endpoint if isinstance(handle.connection_endpoint, str) else ""
    )
    if tmpl is None and _has_ascii_control(raw_conn_orig):
        raise MachineConfigError(
            f"direct_http connection_endpoint contains control characters for machine "
            f"'{handle.machine_id}'",
            details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
        )
    raw_conn_ep = raw_conn_orig.strip()
    host = f"[{raw_conn_ep}]" if _is_bare_ipv6(raw_conn_ep) else (raw_conn_ep or "127.0.0.1")
    remote_port = dial.effective_remote_port

    if tmpl is not None:
        try:
            rendered_raw = tmpl.format(
                host=host,
                port=remote_port,
                machine_id=handle.machine_id,
                sandbox_id=handle.sandbox_id or "",
                namespace=handle.namespace,
                resource_group_id=handle.resource_group_id,
            )
        except (KeyError, ValueError, IndexError) as exc:
            raise MachineConfigError(
                f"Invalid direct_http endpoint_template {raw_tmpl!r} for machine "
                f"'{handle.machine_id}': {exc}",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            ) from exc
        if _has_ascii_control(rendered_raw):
            raise MachineConfigError(
                f"Rendered direct_http endpoint contains control characters for machine "
                f"'{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            )
        candidate = rendered_raw.strip()
        if not candidate or any(ch.isspace() for ch in candidate):
            raise MachineConfigError(
                f"Rendered direct_http endpoint is empty or contains whitespace for machine "
                f"'{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            )
        if "://" not in candidate:
            if _is_bare_ipv6(candidate):
                candidate = f"http://[{candidate}]"
            elif _SCHEME_PREFIX_RE.match(candidate) and not _HOST_PORT_PATH_RE.match(candidate):
                raise MachineConfigError(
                    f"Unsupported scheme in direct_http endpoint {candidate!r} for machine "
                    f"'{handle.machine_id}'",
                    details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
                )
            else:
                candidate = f"http://{candidate}"
    else:
        if not raw_conn_ep or any(ch.isspace() for ch in raw_conn_ep):
            raise MachineConfigError(
                f"direct_http dial requires a valid non-blank handle.connection_endpoint or "
                f"daemon_dial.endpoint_template for machine '{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            )
        if "://" in raw_conn_ep:
            candidate = raw_conn_ep
        elif _is_bare_ipv6(raw_conn_ep):
            candidate = f"http://[{raw_conn_ep}]:{remote_port}"
        elif _BRACKETED_IPV6_PORT_RE.match(raw_conn_ep) or _HOST_PORT_PATH_RE.match(raw_conn_ep):
            candidate = f"http://{raw_conn_ep}"
        elif _BRACKETED_IPV6_ONLY_RE.match(raw_conn_ep):
            candidate = f"http://{raw_conn_ep}:{remote_port}"
        elif _SCHEME_PREFIX_RE.match(raw_conn_ep):
            raise MachineConfigError(
                f"Unsupported scheme in direct_http endpoint {raw_conn_ep!r} for machine "
                f"'{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
            )
        elif "/" in raw_conn_ep:
            candidate = f"http://{raw_conn_ep}"
        else:
            candidate = f"http://{raw_conn_ep}:{remote_port}"

    try:
        parsed = urllib.parse.urlparse(candidate)
        _ = parsed.port
    except ValueError as exc:
        raise MachineConfigError(
            f"Invalid direct_http endpoint URL {candidate!r} for machine '{handle.machine_id}': "
            f"{exc}",
            details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
        ) from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise MachineConfigError(
            f"Unsupported scheme {parsed.scheme!r} in direct_http endpoint {candidate!r} "
            f"for machine '{handle.machine_id}'",
            details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
        )
    if not parsed.hostname:
        raise MachineConfigError(
            f"Invalid direct_http endpoint URL {candidate!r} for machine '{handle.machine_id}'",
            details={"machine_id": handle.machine_id, "dial_mode": "direct_http"},
        )
    return candidate.rstrip("/")


async def _restore_or_reprobe_managed_caps(
    *,
    machine_id: str,
    managed: ManagedDaemon | ManagedSshForward,
    managed_procs: dict[str, Any],
    daemon_caps_by_machine: dict[str, tuple[DaemonCapabilities, str, str]],
    profile_fp: str,
    persist_cache: bool,
    label: str,
    http_client: httpx.AsyncClient | None = None,
) -> ControlEndpoint:
    """Restore cached live daemon capabilities on reuse, or re-probe & tear down on failure."""
    ep_fp = endpoint_dial_fingerprint(managed.endpoint)
    cached = daemon_caps_by_machine.get(machine_id) if persist_cache else None
    needs_restore = (
        persist_cache
        and (cached is None or cached[1] != ep_fp or cached[2] != profile_fp)
    ) or managed.capabilities is None
    if needs_restore:
        if managed.capabilities is not None:
            if persist_cache:
                daemon_caps_by_machine[machine_id] = (managed.capabilities, ep_fp, profile_fp)
        else:
            try:
                async with MachineDaemonClient(
                    managed.endpoint,
                    client=http_client,
                    timeout_seconds=5.0,
                ) as client:
                    probed = await client.get_capabilities()
            except Exception as exc:
                daemon_caps_by_machine.pop(machine_id, None)
                managed_procs.pop(machine_id, None)
                stderr_task = getattr(managed, "stderr_task", None)
                await terminate_process_group(managed.proc, stderr_task=stderr_task)
                err_code = (
                    exc.code if isinstance(exc, MachineUnavailableError) else "machine_unavailable"
                )
                raise MachineUnavailableError(
                    f"{label} failed /v1/capabilities re-probe on {managed.endpoint.control_url}: "
                    f"{exc}",
                    code=err_code,
                    details={"machine_id": machine_id, "dial_mode": managed.endpoint.dial_mode},
                ) from exc
            managed.capabilities = probed
            if persist_cache:
                daemon_caps_by_machine[machine_id] = (probed, ep_fp, profile_fp)
    return managed.endpoint


async def ensure_ssh_forward(
    *,
    handle: MachineHandle,
    profile: MachineBackendProfile,
    token: str,
    daemon_lock: asyncio.Lock,
    ssh_forward_procs: dict[str, ManagedSshForward],
    daemon_caps_by_machine: dict[str, tuple[DaemonCapabilities, str, str]],
    http_client: httpx.AsyncClient | None = None,
    profile_fp: str = "",
    persist_cache: bool = True,
) -> ControlEndpoint:
    """Ensure a hardened, continuously-drained ``ssh -N -L`` forward tunnel is active."""
    dial = profile.daemon_dial
    raw_dest = (
        dial.ssh_host
        or (
            str(profile.opensol_config["destination"]).strip()
            if profile.opensol_config.get("destination")
            else None
        )
        or handle.connection_endpoint
    )
    if not raw_dest:
        raise MachineConfigError(
            f"ssh_forward dial requires daemon_dial.ssh_host or opensol_config.destination "
            f"for machine '{handle.machine_id}'",
            details={"machine_id": handle.machine_id, "dial_mode": "ssh_forward"},
        )
    if dial.ssh_user:
        if any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "@"
            for ch in dial.ssh_user
        ) or dial.ssh_user.startswith("-"):
            raise MachineConfigError(
                f"Invalid ssh_forward ssh_user {dial.ssh_user!r} for machine '{handle.machine_id}'",
                details={"machine_id": handle.machine_id, "dial_mode": "ssh_forward"},
            )
    raw_destination = (
        f"{dial.ssh_user}@{raw_dest}"
        if dial.ssh_user and "@" not in raw_dest
        else raw_dest
    )
    destination = _validate_ssh_destination(raw_destination, machine_id=handle.machine_id)
    remote_port = dial.effective_remote_port
    ssh_port = dial.ssh_port
    if ssh_port is None:
        raw_cfg_port = profile.opensol_config.get("port")
        if (
            not isinstance(raw_cfg_port, bool)
            and isinstance(raw_cfg_port, int)
            and 1 <= raw_cfg_port <= 65535
        ):
            ssh_port = raw_cfg_port

    raw_program = profile.opensol_config.get("program")
    ssh_program = (
        raw_program.strip()
        if isinstance(raw_program, str) and raw_program.strip()
        else "ssh"
    )
    raw_config_file = profile.opensol_config.get("config_file")
    ssh_config_file = (
        raw_config_file.strip()
        if isinstance(raw_config_file, str) and raw_config_file.strip()
        else None
    )

    identity_file = profile.opensol_config.get("identity_file")
    identity_file_clean = (
        identity_file.strip()
        if isinstance(identity_file, str) and identity_file.strip()
        else None
    )
    dial_signature = (
        destination,
        remote_port,
        ssh_port,
        ssh_program,
        ssh_config_file,
        identity_file_clean,
        token,
        tuple(sorted(dial.extra_headers.items())),
        dial.tls_ca,
    )

    async with daemon_lock:
        existing = ssh_forward_procs.get(handle.machine_id)
        if (
            existing is not None
            and existing.proc.returncode is None
            and existing.dial_signature == dial_signature
        ):
            return await _restore_or_reprobe_managed_caps(
                machine_id=handle.machine_id,
                managed=existing,
                managed_procs=ssh_forward_procs,
                daemon_caps_by_machine=daemon_caps_by_machine,
                profile_fp=profile_fp,
                persist_cache=persist_cache,
                label="ssh_forward tunnel",
                http_client=http_client,
            )
        if existing is not None:
            ssh_forward_procs.pop(handle.machine_id, None)
            daemon_caps_by_machine.pop(handle.machine_id, None)
            await terminate_process_group(existing.proc, stderr_task=existing.stderr_task)

        local_port = allocate_loopback_port()
        argv = [
            ssh_program,
            "-N",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        ]
        if ssh_config_file is not None:
            argv.extend(["-F", ssh_config_file])
        if ssh_port is not None:
            argv.extend(["-p", str(ssh_port)])
        if identity_file_clean is not None:
            argv.extend(["-i", identity_file_clean])
        argv.extend(["--", destination])

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise MachineUnavailableError(
                f"Failed to launch ssh_forward tunnel for '{handle.machine_id}': {exc}",
                details={"machine_id": handle.machine_id, "destination": destination},
            ) from exc

        # Continuously drain stderr into a shared bounded buffer so long-lived SSH tunnels
        # never deadlock and timeout diagnostics remain readable even after cancelling stderr_task.
        stderr_buf = bytearray()
        stderr_task = asyncio.create_task(
            _drain_bounded_stderr(proc.stderr, buf=stderr_buf),
            name=f"kaly-ssh-stderr-{handle.machine_id}",
        )

        async def _read_ssh_stderr() -> str:
            if stderr_task.done():
                if not stderr_task.cancelled():
                    with contextlib.suppress(Exception):
                        return stderr_task.result().decode("utf-8", errors="replace").strip()
                return bytes(stderr_buf).decode("utf-8", errors="replace").strip()
            try:
                data = await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.2)
                return data.decode("utf-8", errors="replace").strip()
            except (TimeoutError, Exception):
                return bytes(stderr_buf).decode("utf-8", errors="replace").strip()

        endpoint = ControlEndpoint(
            control_url=f"http://127.0.0.1:{local_port}",
            control_token=token,
            dial_mode="ssh_forward",
            extra_headers=dict(dial.extra_headers),
            tls_ca=dial.tls_ca,
        )

        caps = await wait_for_daemon_ready(
            proc=proc,
            endpoint=endpoint,
            timeout_seconds=min(profile.readiness_timeout_seconds, 10.0),
            machine_id=handle.machine_id,
            label="ssh_forward tunnel",
            read_stderr=_read_ssh_stderr,
            http_client=http_client,
            stderr_task=stderr_task,
        )
        if persist_cache:
            daemon_caps_by_machine[handle.machine_id] = (
                caps,
                endpoint_dial_fingerprint(endpoint),
                profile_fp,
            )
        ssh_forward_procs[handle.machine_id] = ManagedSshForward(
            proc=proc,
            endpoint=endpoint,
            port=local_port,
            stderr_task=stderr_task,
            capabilities=caps,
            dial_signature=dial_signature,
        )
        return endpoint


async def ensure_local_daemon(
    *,
    handle: MachineHandle,
    profile: MachineBackendProfile,
    layout: Mapping[str, str],
    default_daemon_binary: str,
    default_daemon_args: tuple[str, ...],
    default_oar_sessions_root: str | None,
    daemon_lock: asyncio.Lock,
    daemon_procs: dict[str, ManagedDaemon],
    daemon_caps_by_machine: dict[str, tuple[DaemonCapabilities, str, str]],
    profile_fp: str = "",
    persist_cache: bool = True,
) -> ControlEndpoint:
    """Spawn (or reuse) a local Tier-2 Go daemon bound to loopback + UDS proxy."""
    dial = profile.daemon_dial
    daemon_binary = dial.daemon_binary or default_daemon_binary
    daemon_args = (
        dial.daemon_args
        if dial.daemon_binary is not None or dial.daemon_args
        else default_daemon_args
    )
    runtime_dir = layout["runtime_dir"]
    workspace_dir = layout["workspace_dir"]
    oar_root = (
        dial.oar_sessions_root
        or default_oar_sessions_root
        or layout.get("oar_sessions_root")
    )
    dial_signature = (
        daemon_binary,
        tuple(daemon_args),
        dial.port,
        dial.control_token,
        tuple(sorted(dial.extra_headers.items())),
        dial.enable_files,
        dial.files_mode,
        dial.enable_oar,
        oar_root,
        dial.oar_runner_cmd,
    )
    async with daemon_lock:
        existing = daemon_procs.get(handle.machine_id)
        if (
            existing is not None
            and existing.proc.returncode is None
            and existing.dial_signature == dial_signature
        ):
            return await _restore_or_reprobe_managed_caps(
                machine_id=handle.machine_id,
                managed=existing,
                managed_procs=daemon_procs,
                daemon_caps_by_machine=daemon_caps_by_machine,
                profile_fp=profile_fp,
                persist_cache=persist_cache,
                label="Local Machine daemon",
            )
        if existing is not None:
            daemon_procs.pop(handle.machine_id, None)
            daemon_caps_by_machine.pop(handle.machine_id, None)
            await terminate_process_group(existing.proc)

        if dial.port is None or dial.port == 0:
            port = allocate_loopback_port()
        else:
            assert_loopback_port_available(dial.port)
            port = dial.port

        token = dial.control_token or secrets.token_hex(32)
        proxy_uds, stderr_log = await anyio.to_thread.run_sync(
            prepare_daemon_dirs_sync, runtime_dir, oar_root if dial.enable_oar else None
        )

        argv = [
            daemon_binary,
            *daemon_args,
            "--control-listen",
            f"127.0.0.1:{port}",
            "--proxy-listen",
            "127.0.0.1:0",
            "--proxy-uds",
            proxy_uds,
            "--runtime-dir",
            runtime_dir,
            f"--enable-files={'true' if dial.enable_files else 'false'}",
            f"--enable-oar={'true' if dial.enable_oar else 'false'}",
        ]
        if dial.enable_files:
            argv.extend(["--files-root", workspace_dir, "--files-mode", dial.files_mode])
        if dial.enable_oar:
            if oar_root:
                argv.extend(["--oar-sessions-root", oar_root])
            argv.extend(["--oar-runner-cmd", dial.oar_runner_cmd])

        child_env = {k: os.environ[k] for k in _SAFE_LOCAL_ENV_VARS if k in os.environ}
        child_env["HOME"] = layout["home_dir"]
        child_env["KALY_MACHINE_CONTROL_TOKEN"] = token

        try:
            log_fh = await anyio.to_thread.run_sync(lambda: Path(stderr_log).open("wb"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=workspace_dir,
                    env=child_env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=log_fh,
                    start_new_session=True,
                )
            finally:
                await anyio.to_thread.run_sync(log_fh.close)
        except OSError as exc:
            raise MachineUnavailableError(
                f"Failed to launch local Machine daemon '{daemon_binary}': {exc}",
                details={"machine_id": handle.machine_id, "binary": daemon_binary},
            ) from exc

        endpoint = ControlEndpoint(
            control_url=f"http://127.0.0.1:{port}",
            control_token=token,
            dial_mode="local_uds",
            proxy_uds=proxy_uds,
            extra_headers=dict(dial.extra_headers),
        )

        async def _read_local_stderr() -> str:
            return await anyio.to_thread.run_sync(read_stderr_tail_sync, stderr_log)

        daemon_caps = await wait_for_daemon_ready(
            proc=proc,
            endpoint=endpoint,
            timeout_seconds=min(profile.readiness_timeout_seconds, 15.0),
            machine_id=handle.machine_id,
            label="Local Machine daemon",
            read_stderr=_read_local_stderr,
        )
        daemon_procs[handle.machine_id] = ManagedDaemon(
            proc=proc,
            endpoint=endpoint,
            port=port,
            capabilities=daemon_caps,
            dial_signature=dial_signature,
        )
        if persist_cache:
            daemon_caps_by_machine[handle.machine_id] = (
                daemon_caps,
                endpoint_dial_fingerprint(endpoint),
                profile_fp,
            )
        return endpoint
