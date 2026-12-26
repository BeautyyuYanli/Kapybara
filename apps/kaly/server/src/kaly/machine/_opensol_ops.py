"""Internal OpenSOL O4 transfer, archive streaming, and Layer-3 process helpers.

Extracted from ``opensol_runtime.py`` to keep ``OpenSolMachineRuntime`` focused
on pooling, leases, and lifecycle orchestration while centralizing:
- Bounded async stream collection with guaranteed ``aclose()`` cleanup.
- Layered O4 file read/write/download with workspace containment and ``ro`` enforcement.
- Layer-3 ``ProcessManager`` & ``Terminal`` dispatch with strict upfront parameter
  validation, ``(machine_id, process_id) -> pty`` tracking for ``tmux`` / ``envd``,
  and ``timed_out=True`` mapping on ``wait``.
"""

from __future__ import annotations

import contextlib
import math
import mimetypes
import re
import shutil
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

import anyio

from .backend import (
    MachineBackendProfile,
    MachineConfigError,
    MachineError,
    MachineHandle,
    MachineLease,
    MachineUnsupportedError,
)

if TYPE_CHECKING:
    from .opensol_runtime import OpenSolMachineRuntime

DEFAULT_SANDBOX_WORKSPACE = "/workspace"
DEFAULT_MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024  # 1 GiB


def match_error_class(exc: BaseException, opensol_mod: Any, name: str) -> bool:
    err_cls = getattr(opensol_mod, name, None)
    return (
        isinstance(err_cls, type)
        and issubclass(err_cls, BaseException)
        and isinstance(exc, err_cls)
    )


def normalize_command(
    command: Sequence[str] | str,
    *,
    shell: bool,
) -> tuple[bool, str | list[str]]:
    if shell or isinstance(command, str):
        script = command if isinstance(command, str) else " ".join(command)
        return True, script
    argv = list(command)
    if not argv:
        raise MachineConfigError("exec command argv must be non-empty")
    return False, argv


def resolve_workspace_root(handle: MachineHandle, profile: MachineBackendProfile) -> str:
    if handle.local_layout and "workspace_dir" in handle.local_layout:
        return handle.local_layout["workspace_dir"]
    spec_wd = profile.default_sandbox_spec.get("working_dir")
    if isinstance(spec_wd, str) and spec_wd.strip():
        return spec_wd.strip()
    return DEFAULT_SANDBOX_WORKSPACE


_SAFE_LOCAL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def sanitize_content_disposition_filename(filename: str) -> str:
    """Sanitize a filename for HTTP ``Content-Disposition`` headers."""
    cleaned = filename.replace("\r", "").replace("\n", "").replace('"', "_").replace("\\", "_")
    cleaned = cleaned.strip()
    return cleaned or "download.bin"


def _validate_local_segment(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned in (".", "..") or not _SAFE_LOCAL_SEGMENT_RE.match(cleaned):
        raise MachineConfigError(
            f"Invalid {field_name} segment {value!r} for managed local layout",
            details={field_name: value},
        )
    return cleaned


def create_local_layout_sync(
    local_root: str | None,
    namespace: str,
    machine_id: str,
) -> dict[str, str]:
    """Atomically create isolated ``0700`` ``(root_dir, home_dir, workspace_dir)``."""
    base = (
        Path(local_root).resolve()
        if local_root
        else (Path(tempfile.gettempdir()) / "kaly-machines").resolve()
    )
    ns = _validate_local_segment(namespace, "namespace")
    mid = _validate_local_segment(machine_id, "machine_id")
    root_dir = (base / ns / mid).resolve()
    home_dir = (root_dir / "home").resolve()
    workspace_dir = (root_dir / "workspace").resolve()
    for d in (root_dir, home_dir, workspace_dir):
        d.mkdir(parents=True, mode=0o700, exist_ok=True)
    return {
        "root_dir": str(root_dir),
        "home_dir": str(home_dir),
        "workspace_dir": str(workspace_dir),
    }


def remove_local_dirs_sync(local_layout: Mapping[str, str]) -> None:
    """Best-effort recursive cleanup of a managed local machine layout."""
    root = local_layout.get("root_dir")
    if root:
        shutil.rmtree(Path(root), ignore_errors=True)


def extra_exclude_prefixes(
    handle: MachineHandle,
    profile: MachineBackendProfile,
    workspace_root: str,
) -> tuple[str, ...]:
    """Return any workspace-relative exclude prefixes for portable snapshots."""
    return ()


def resolve_workspace_relative_path(workspace_root: str, rel_path: str) -> str:
    """Validate and resolve a relative path strictly inside ``workspace_root``."""
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise PermissionError(f"Invalid file path: {rel_path!r}")
    if rel_path.startswith("/"):
        raise PermissionError(f"Absolute file paths are forbidden: {rel_path!r}")
    cleaned = rel_path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or cleaned == ".":
        raise PermissionError(f"Invalid empty file path: {rel_path!r}")
    parts = cleaned.split("/")
    for seg in parts:
        if seg in ("", ".", ".."):
            raise PermissionError(f"Path traversal segment forbidden: {rel_path!r}")
    return str(PurePosixPath(workspace_root) / PurePosixPath(*parts))


def assert_local_path_within_workspace_sync(workspace_root: str, target_path: str) -> None:
    """Reject symlink escapes outside ``workspace_root`` for local-filesystem targets."""
    root_real = Path(workspace_root).resolve()
    candidate = Path(target_path).resolve(strict=False)
    if candidate != root_real and not candidate.is_relative_to(root_real):
        raise PermissionError(f"Path escapes workspace root via symlink: {target_path!r}")


async def collect_async_stream(
    stream: Any,
    *,
    max_bytes: int | None = None,
) -> bytes:
    """Collect bytes from an OpenSOL ``AsyncByteStream`` or async iterator with ``aclose()``."""
    if isinstance(stream, (bytes, bytearray)):
        data = bytes(stream)
        if max_bytes is not None and len(data) > max_bytes:
            raise MachineConfigError(f"Stream exceeds max_bytes ({max_bytes})")
        return data
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in stream:
            raw = bytes(chunk)
            total += len(raw)
            if max_bytes is not None and total > max_bytes:
                raise MachineConfigError(f"Stream exceeds max_bytes ({max_bytes})")
            chunks.append(raw)
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await aclose()
    return b"".join(chunks)


async def iter_bytes_chunks(data: bytes, chunk_size: int = 65536) -> AsyncIterator[bytes]:
    for idx in range(0, len(data), chunk_size):
        yield data[idx : idx + chunk_size]


def _supports_o4_file_transfer(lease: MachineLease) -> bool:
    if not lease.capabilities.files.enabled:
        return False
    if lease.connection is not None:
        cap_fn = getattr(lease.connection, "capabilities", None)
        if callable(cap_fn):
            conn_caps = cap_fn()
            if isinstance(conn_caps, Mapping):
                transfer = conn_caps.get("transfer")
                return isinstance(transfer, Mapping) and transfer.get("file") is True
            transfer_attr = getattr(conn_caps, "transfer", None)
            if transfer_attr is not None:
                return bool(getattr(transfer_attr, "file", False))
            return False
    if lease.capabilities.files.via == "opensol_transfer":
        return True
    raw_conn = lease.capabilities.opensol_raw.get("connection")
    transfer = raw_conn.get("transfer") if isinstance(raw_conn, Mapping) else None
    return isinstance(transfer, Mapping) and transfer.get("file") is True


async def _transfer_read_bytes(
    runtime: OpenSolMachineRuntime,
    handle: MachineHandle,
    path: str,
    *,
    operation_label: str,
) -> bytes:
    if handle.capabilities is not None and not handle.capabilities.files.enabled:
        raise MachineUnsupportedError(
            f"File {operation_label} is disabled on machine '{handle.machine_id}' "
            f"({handle.backend_type})"
        )
    opensol_mod = runtime._require_opensol()
    async with await runtime.acquire(handle, enable_keepalive=False) as lease:
        if lease.connection is None or not _supports_o4_file_transfer(lease):
            raise MachineUnsupportedError(
                f"File {operation_label} is unsupported on machine '{handle.machine_id}' "
                f"({handle.backend_type})"
            )
        workspace_root = resolve_workspace_root(handle, lease.profile)
        full_path = resolve_workspace_relative_path(workspace_root, path)
        if handle.local_layout is not None:
            await anyio.to_thread.run_sync(
                assert_local_path_within_workspace_sync, workspace_root, full_path
            )
        try:
            return bytes(await lease.connection.download_file(full_path))
        except Exception as exc:
            mapped = await runtime._map_ambiguous_not_found(
                exc,
                opensol_mod,
                handle=handle,
                sandbox=lease.sandbox,
                operation="download_file",
                file_not_found_on_alive=True,
            )
            raise mapped from exc


async def run_transfer_read_file(
    runtime: OpenSolMachineRuntime,
    handle: MachineHandle,
    path: str,
    *,
    offset: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    raw = await _transfer_read_bytes(runtime, handle, path, operation_label="read")
    total_size = len(raw)
    start = max(0, offset or 0)
    sliced = raw[start:] if limit is None else raw[start : start + max(0, limit)]
    return {
        "path": path,
        "content": sliced.decode("utf-8", errors="replace"),
        "size": total_size,
        "truncated": (start + len(sliced)) < total_size,
    }


async def run_transfer_write_file(
    runtime: OpenSolMachineRuntime,
    handle: MachineHandle,
    path: str,
    data: bytes,
) -> dict[str, Any]:
    if handle.capabilities is not None and not handle.capabilities.files.enabled:
        raise MachineUnsupportedError(
            f"File write is disabled on machine '{handle.machine_id}' ({handle.backend_type})"
        )
    if handle.capabilities is not None and handle.capabilities.files.mode == "ro":
        raise PermissionError(
            f"File write is forbidden on read-only machine '{handle.machine_id}'"
        )
    opensol_mod = runtime._require_opensol()
    async with await runtime.acquire(handle, enable_keepalive=False) as lease:
        if lease.connection is None or not _supports_o4_file_transfer(lease):
            raise MachineUnsupportedError(
                f"File write is unsupported on machine '{handle.machine_id}' "
                f"({handle.backend_type})"
            )
        if lease.capabilities.files.mode == "ro":
            raise PermissionError(
                f"File write is forbidden on read-only machine '{handle.machine_id}'"
            )
        workspace_root = resolve_workspace_root(handle, lease.profile)
        full_path = resolve_workspace_relative_path(workspace_root, path)
        if handle.local_layout is not None:
            await anyio.to_thread.run_sync(
                assert_local_path_within_workspace_sync, workspace_root, full_path
            )
        try:
            await lease.connection.upload_file(full_path, data)
        except Exception as exc:
            mapped = await runtime._map_ambiguous_not_found(
                exc,
                opensol_mod,
                handle=handle,
                sandbox=lease.sandbox,
                operation="upload_file",
                file_not_found_on_alive=True,
            )
            raise mapped from exc
    return {"path": path, "bytes_written": len(data)}


async def run_transfer_download_file(
    runtime: OpenSolMachineRuntime,
    handle: MachineHandle,
    path: str,
    *,
    max_binary_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    raw = await _transfer_read_bytes(runtime, handle, path, operation_label="download")
    if len(raw) > max_binary_bytes:
        raise MachineError(
            f"Downloaded file exceeds max_binary_bytes ({max_binary_bytes})",
            code="payload_too_large",
            details={"size": len(raw), "max_binary_bytes": max_binary_bytes},
        )
    filename = sanitize_content_disposition_filename(PurePosixPath(path).name or "download.bin")
    guessed, _ = mimetypes.guess_type(filename)
    return {
        "content": raw,
        "content_type": guessed or "application/octet-stream",
        "content_disposition": f'attachment; filename="{filename}"',
    }


def extract_outcome_fields(outcome: Any) -> dict[str, Any]:
    if outcome is None:
        return {"exit_code": None, "signal": None, "native_result": None}
    exit_obj = getattr(outcome, "exit", None)
    exit_code = getattr(exit_obj, "code", None) if exit_obj is not None else None
    sig = getattr(exit_obj, "signal", None) if exit_obj is not None else None
    native_result = getattr(outcome, "native_result", None)
    return {
        "exit_code": exit_code,
        "signal": sig,
        "native_result": native_result,
    }


def _parse_int_param(raw: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(raw, bool):
        raise MachineConfigError(f"Expected integer for '{name}', got bool {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise MachineConfigError(f"Invalid integer for '{name}': {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise MachineConfigError(f"'{name}' must be >= {min_value}, got {value}")
    return value


def _parse_optional_positive_float_param(raw: Any, name: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise MachineConfigError(f"Expected number for '{name}', got bool {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise MachineConfigError(f"Invalid number for '{name}': {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise MachineConfigError(f"'{name}' must be finite and > 0, got {raw!r}")
    return value


def parse_pty_size(args: Mapping[str, Any]) -> tuple[int, int] | None:
    raw_pty = args.get("pty")
    if raw_pty is None or raw_pty is False:
        return None
    if raw_pty is True:
        cols = _parse_int_param(args.get("cols", 80), "cols", min_value=1)
        rows = _parse_int_param(args.get("rows", 24), "rows", min_value=1)
        return (cols, rows)
    if isinstance(raw_pty, Mapping):
        cols = _parse_int_param(raw_pty.get("cols", 80), "pty.cols", min_value=1)
        rows = _parse_int_param(raw_pty.get("rows", 24), "pty.rows", min_value=1)
        return (cols, rows)
    if isinstance(raw_pty, (list, tuple)) and len(raw_pty) == 2:
        cols = _parse_int_param(raw_pty[0], "pty[0]", min_value=1)
        rows = _parse_int_param(raw_pty[1], "pty[1]", min_value=1)
        return (cols, rows)
    raise MachineConfigError(f"Invalid pty specification: {raw_pty!r}")


_TERMINAL_PROCESS_STATES = frozenset(
    {"completed", "exited", "dead", "terminated", "failed", "signaled", "stopped", "done"}
)


def _is_terminal_process_info(info: Any) -> bool:
    if getattr(info, "outcome", None) is not None:
        return True
    return str(getattr(info, "state", "")).lower() in _TERMINAL_PROCESS_STATES


async def _resolve_process_pty_hint(
    runtime: OpenSolMachineRuntime,
    *,
    machine_id: str,
    pid: str,
    explicit_pty: bool | None,
    pm: Any,
    lease: MachineLease,
) -> bool | None:
    """Resolve ``ProcessRef.pty`` from explicit arg, tracked spawn map, ``pm.list()``, or modes."""
    if explicit_pty is not None:
        return explicit_pty
    tracked = runtime.get_process_pty(machine_id, pid)
    if tracked is not None:
        return tracked
    # Try pm.list() once if ProcessManager supports listing (survives worker restarts).
    list_supported = bool(lease.capabilities.processes.get("list", False))
    if list_supported:
        with contextlib.suppress(Exception):
            gen_before_list = runtime.snapshot_process_pty_gen()
            items = await pm.list()
            found_pty: bool | None = None
            active_pids: set[str] = set()
            for info in items:
                ref = getattr(info, "process", None)
                ref_id = str(getattr(ref, "id", ""))
                ref_pty = getattr(ref, "pty", None)
                if not ref_id:
                    continue
                if _is_terminal_process_info(info):
                    runtime.forget_process_pty(machine_id, ref_id, before_gen=gen_before_list)
                    if ref_id == pid and isinstance(ref_pty, bool):
                        found_pty = ref_pty
                elif isinstance(ref_pty, bool):
                    active_pids.add(ref_id)
                    runtime.record_process_pty(
                        machine_id, ref_id, ref_pty, if_not_modified_since_gen=gen_before_list
                    )
                    if ref_id == pid:
                        found_pty = ref_pty
                else:
                    active_pids.add(ref_id)
            runtime.prune_process_pty(machine_id, active_pids, before_gen=gen_before_list)
            if found_pty is not None:
                return found_pty
    # Fallback: if all declared spawn_modes agree on one pty value (e.g. tmux -> always True).
    raw_modes = lease.capabilities.processes.get("spawn_modes")
    if isinstance(raw_modes, list) and raw_modes:
        pty_vals = {
            m.get("pty")
            for m in raw_modes
            if isinstance(m, Mapping) and isinstance(m.get("pty"), bool)
        }
        if len(pty_vals) == 1:
            return next(iter(pty_vals))
    return None


async def run_process_operation(
    runtime: OpenSolMachineRuntime,
    handle: MachineHandle,
    *,
    action: Literal[
        "spawn",
        "inspect",
        "wait",
        "list",
        "input",
        "signal",
        "kill",
        "output_read",
        "terminal_screen",
        "terminal_tail",
    ],
    params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch a capability-gated OpenSOL Layer-3 ProcessManager / Terminal operation."""
    args = dict(params) if params is not None else {}

    # Validate & convert all caller parameters BEFORE invoking OpenSOL so bad types
    # always map deterministically to MachineConfigError (400), never 500/502.
    valid_actions = {
        "spawn",
        "inspect",
        "wait",
        "list",
        "input",
        "signal",
        "kill",
        "output_read",
        "terminal_screen",
        "terminal_tail",
    }
    if action not in valid_actions:
        raise MachineConfigError(f"Unknown process action: {action!r}")

    spawn_argv: list[str] | None = None
    spawn_pty_size: tuple[int, int] | None = None
    spawn_env: dict[str, str] | None = None
    spawn_cwd: str | None = None
    spawn_stdin = False

    pid = ""
    explicit_pty: bool | None = None
    wait_timeout: float | None = None
    input_bytes = b""
    input_close = False
    signal_num = 15
    output_cursor_raw: str | None = None
    output_direction: Literal["forward", "backward"] = "forward"
    output_max_bytes = 65536
    output_channel_filter: str | None = None
    tail_lines = 50

    if action == "spawn":
        cmd = args.get("cmd")
        if not isinstance(cmd, (str, list)) or not cmd:
            raise MachineConfigError("process_spawn requires non-empty 'cmd'")
        is_shell, norm = normalize_command(cmd, shell=isinstance(cmd, str))
        spawn_argv = ["/bin/sh", "-c", norm] if is_shell and isinstance(norm, str) else list(norm)
        spawn_pty_size = parse_pty_size(args)
        raw_env = args.get("env")
        if raw_env is not None and not isinstance(raw_env, Mapping):
            raise MachineConfigError("process_spawn 'env' must be an object mapping")
        spawn_env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else None
        )
        raw_cwd = args.get("cwd")
        if raw_cwd is not None and not isinstance(raw_cwd, str):
            raise MachineConfigError("process_spawn 'cwd' must be a string")
        spawn_cwd = raw_cwd
        spawn_stdin = bool(args.get("stdin", False))
    elif action != "list":
        pid = str(args.get("process_id") or "").strip()
        if not pid:
            raise MachineConfigError(f"process_{action} requires 'process_id'")
        raw_pty = args.get("pty")
        if raw_pty is not None:
            if not isinstance(raw_pty, bool):
                raise MachineConfigError(f"process_{action} 'pty' must be a boolean")
            explicit_pty = raw_pty

        if action == "wait":
            wait_timeout = _parse_optional_positive_float_param(
                args.get("timeout_seconds"), "timeout_seconds"
            )
        elif action == "input":
            raw_data = args.get("data")
            if raw_data is not None and not isinstance(raw_data, str):
                raise MachineConfigError("process_input 'data' must be a string")
            input_bytes = (raw_data or "").encode("utf-8")
            input_close = bool(args.get("close", False))
        elif action == "signal":
            signal_num = _parse_int_param(args.get("signal", 15), "signal", min_value=1)
        elif action == "output_read":
            raw_cursor = args.get("cursor")
            if raw_cursor is not None and not isinstance(raw_cursor, str):
                raise MachineConfigError("output_read 'cursor' must be a string")
            output_cursor_raw = raw_cursor if raw_cursor else None
            direction_raw = str(args.get("direction") or "forward")
            if direction_raw not in ("forward", "backward"):
                raise MachineConfigError(
                    "output_read 'direction' must be 'forward' or 'backward', "
                    f"got {direction_raw!r}"
                )
            output_direction = "backward" if direction_raw == "backward" else "forward"
            raw_limit = args.get("max_bytes", args.get("limit"))
            output_max_bytes = (
                _parse_int_param(raw_limit, "max_bytes", min_value=1)
                if raw_limit is not None
                else 65536
            )
            raw_ch = args.get("channel")
            if raw_ch is not None and not isinstance(raw_ch, str):
                raise MachineConfigError("output_read 'channel' must be a string")
            output_channel_filter = raw_ch
        elif action == "terminal_tail":
            tail_lines = _parse_int_param(args.get("lines", 50), "lines", min_value=1)

    opensol_mod = runtime._require_opensol()
    async with await runtime.acquire(handle, enable_keepalive=False) as lease:
        pm = lease.process_manager
        if pm is None:
            raise MachineUnsupportedError(
                f"Layer-3 ProcessManager is not enabled on machine '{handle.machine_id}' "
                f"({handle.backend_type})"
            )
        try:
            if action == "list":
                gen_before_list = runtime.snapshot_process_pty_gen()
                items = await pm.list()
                out_items: list[dict[str, Any]] = []
                active_pids: set[str] = set()
                for info in items:
                    proc_ref = getattr(info, "process", None)
                    ref_id = str(getattr(proc_ref, "id", ""))
                    ref_pty = getattr(proc_ref, "pty", None)
                    if ref_id:
                        if _is_terminal_process_info(info):
                            runtime.forget_process_pty(
                                handle.machine_id, ref_id, before_gen=gen_before_list
                            )
                        elif isinstance(ref_pty, bool):
                            active_pids.add(ref_id)
                            runtime.record_process_pty(
                                handle.machine_id,
                                ref_id,
                                ref_pty,
                                if_not_modified_since_gen=gen_before_list,
                            )
                        else:
                            active_pids.add(ref_id)
                    outcome_fields = extract_outcome_fields(getattr(info, "outcome", None))
                    out_items.append(
                        {
                            "id": ref_id,
                            "pty": ref_pty,
                            "state": str(getattr(info, "state", "")),
                            "native_state": getattr(info, "native_state", None),
                            **outcome_fields,
                        }
                    )
                runtime.prune_process_pty(
                    handle.machine_id, active_pids, before_gen=gen_before_list
                )
                return {"processes": out_items}

            if action == "spawn":
                assert spawn_argv is not None
                proc = await pm.spawn(
                    spawn_argv,
                    cwd=spawn_cwd,
                    env=spawn_env,
                    stdin=spawn_stdin,
                    pty=spawn_pty_size,
                )
                proc_ref = proc.ref
                spawned_id = str(proc_ref.id)
                spawned_pty = getattr(proc_ref, "pty", None)
                if isinstance(spawned_pty, bool):
                    runtime.record_process_pty(handle.machine_id, spawned_id, spawned_pty)
                return {
                    "process_id": spawned_id,
                    "pty": spawned_pty,
                }

            resolved_pty = await _resolve_process_pty_hint(
                runtime,
                machine_id=handle.machine_id,
                pid=pid,
                explicit_pty=explicit_pty,
                pm=pm,
                lease=lease,
            )
            pm_backend_name = str(getattr(pm, "backend", handle.backend_type))
            proc_ref = opensol_mod.ProcessRef(pm_backend_name, pid, pty=resolved_pty)
            proc = pm.get(proc_ref)

            if action == "inspect":
                gen_before_inspect = runtime.snapshot_process_pty_gen()
                info = await proc.inspect()
                info_ref = getattr(info, "process", None)
                info_pty = getattr(info_ref, "pty", None)
                state_str = str(getattr(info, "state", ""))
                outcome_obj = getattr(info, "outcome", None)
                if _is_terminal_process_info(info):
                    runtime.forget_process_pty(
                        handle.machine_id, pid, before_gen=gen_before_inspect
                    )
                elif isinstance(info_pty, bool):
                    runtime.record_process_pty(
                        handle.machine_id,
                        pid,
                        info_pty,
                        if_not_modified_since_gen=gen_before_inspect,
                    )
                outcome_fields = extract_outcome_fields(outcome_obj)
                return {
                    "process_id": pid,
                    "state": state_str,
                    "native_state": getattr(info, "native_state", None),
                    **outcome_fields,
                }
            if action == "wait":
                gen_before_wait = runtime.snapshot_process_pty_gen()
                try:
                    outcome = await proc.wait(timeout=wait_timeout)
                except Exception as wait_exc:
                    if wait_timeout is not None and match_error_class(
                        wait_exc, opensol_mod, "TimeoutError"
                    ):
                        return {
                            "process_id": pid,
                            "timed_out": True,
                            "exit_code": None,
                            "signal": None,
                            "native_result": None,
                        }
                    raise
                runtime.forget_process_pty(handle.machine_id, pid, before_gen=gen_before_wait)
                outcome_fields = extract_outcome_fields(outcome)
                return {"process_id": pid, "timed_out": False, **outcome_fields}
            if action == "input":
                if input_bytes:
                    await proc.send_input(input_bytes)
                if input_close:
                    await proc.close_stdin()
                return {"process_id": pid, "written": len(input_bytes)}
            if action == "signal":
                await proc.signal(signal_num)
                return {"process_id": pid, "signal": signal_num}
            if action == "kill":
                gen_before_kill = runtime.snapshot_process_pty_gen()
                await proc.kill()
                runtime.forget_process_pty(handle.machine_id, pid, before_gen=gen_before_kill)
                return {"process_id": pid, "killed": True}
            if action == "output_read":
                cursor_obj = (
                    opensol_mod.OutputCursor(output_cursor_raw)
                    if output_cursor_raw is not None
                    else None
                )
                page = await proc.output.read(
                    cursor=cursor_obj,
                    direction=output_direction,
                    max_bytes=output_max_bytes,
                )
                raw_chunks = list(getattr(page, "chunks", ()) or ())
                filtered_chunks = [
                    c
                    for c in raw_chunks
                    if not output_channel_filter
                    or output_channel_filter == "combined"
                    or getattr(c, "channel", None) in (output_channel_filter, "combined")
                ]
                combined_bytes = b"".join(bytes(c.data) for c in filtered_chunks)
                before_cur = getattr(page, "before", None)
                after_cur = getattr(page, "after", None)
                return {
                    "process_id": pid,
                    "data": combined_bytes.decode("utf-8", errors="replace"),
                    "chunks": [
                        {
                            "channel": str(getattr(c, "channel", "combined")),
                            "data": bytes(c.data).decode("utf-8", errors="replace"),
                        }
                        for c in filtered_chunks
                    ],
                    "before": str(before_cur.value) if before_cur is not None else None,
                    "after": str(after_cur.value) if after_cur is not None else None,
                    "at_head": getattr(page, "at_head", None),
                    "at_tail": bool(getattr(page, "at_tail", False)),
                    "eof": bool(getattr(page, "at_tail", False)),
                }
            if action == "terminal_screen":
                screen = await proc.terminal.screen()
                lines = list(getattr(screen, "lines", ()) or ())
                return {
                    "process_id": pid,
                    "cols": int(getattr(screen, "cols", 0)),
                    "rows": int(getattr(screen, "rows", 0)),
                    "lines": lines,
                    "screen": "\n".join(lines),
                }
            if action == "terminal_tail":
                page = await proc.terminal.tail(lines=tail_lines)
                lines = list(getattr(page, "lines", ()) or ())
                before_cur = getattr(page, "before", None)
                after_cur = getattr(page, "after", None)
                return {
                    "process_id": pid,
                    "lines": lines,
                    "tail": "\n".join(lines),
                    "before": str(before_cur.value) if before_cur is not None else None,
                    "after": str(after_cur.value) if after_cur is not None else None,
                    "at_head": getattr(page, "at_head", None),
                    "at_tail": bool(getattr(page, "at_tail", False)),
                }
            raise MachineConfigError(f"Unknown process action: {action!r}")
        except MachineError:
            raise
        except Exception as exc:
            mapped = await runtime._map_ambiguous_not_found(
                exc,
                opensol_mod,
                handle=handle,
                sandbox=lease.sandbox,
                operation=f"process.{action}",
            )
            raise mapped from exc
