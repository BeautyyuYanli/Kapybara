"""Direct Machine command execution (``LocalMachineCommandDispatcher``) and Redis RPC consumer.

Implements Design 01 §1 (LD-5) and Proposal §4.1:
- ``LocalMachineCommandDispatcher`` implements
  ``voltagent.gateway.machine_dispatch.MachineCommandDispatcher`` directly over
  ``MachineBackendRegistry``, ``KeepAwakeManager``, ``PortableSnapshotBackend``,
  ``TransportdControlClient``, and ``ArtifactStore``, mapping domain errors onto
  structured ``GatewayHTTPError`` statuses.
- ``MachineRpcWorker`` runs inside ``MODE=worker`` with zero inbound TCP ports,
  acquiring a bounded concurrency permit BEFORE consuming ``MACHINE_RPC_REQUEST_QUEUE``
  via ``BLPOP``, translating wire base64 payloads, and pushing ``MachineRpcResponse``
  to ``machine_rpc_reply_key(request_id)`` with ``EXPIRE 60``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import logging
import mimetypes
import os
import stat
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import anyio
from sqlmodel import col, select

from voltagent.gateway.errors import GatewayHTTPError
from voltagent.gateway.machine_dispatch import (
    MACHINE_RPC_REQUEST_QUEUE,
    MachineRpcError,
    MachineRpcRequest,
    MachineRpcResponse,
    machine_rpc_reply_key,
)
from voltagent.machine.backend import (
    ControlEndpoint,
    MachineBackend,
    MachineConfigError,
    MachineCreateSpec,
    MachineHandle,
    MachineLostError,
    MachineUnavailableError,
    SnapshotError,
    TransportdError,
)
from voltagent.machine.keepalive import KeepAwakeManager, KeepAwakeState
from voltagent.machine.registry import MachineBackendRegistry
from voltagent.machine.snapshots import PortableSnapshotBackend
from voltagent.machine.transportd_client import TransportdControlClient
from voltagent.spi.protocols import ArtifactStore
from voltagent.spi.standalone import LocalFsArtifactStore
from voltagent.storage.db import Database
from voltagent.storage.ids import new_id
from voltagent.storage.models import Machine
from voltagent.storage.redis import RedisClient

from ._fs import write_bytes_atomic

logger = logging.getLogger(__name__)

_DEFAULT_MAX_BINARY_BYTES = 16 * 1024 * 1024  # 16 MiB
_DEFAULT_REPLY_TTL_SECONDS = 60
_T = TypeVar("_T")


def _map_domain_error(exc: Exception) -> GatewayHTTPError:
    """Translate Machine/Transport/OS domain exceptions into ``GatewayHTTPError``.

    Status mappings:
    - ``GatewayHTTPError``: passed through unchanged.
    - ``MachineLostError`` -> ``410 machine_lost``
    - ``MachineUnavailableError`` -> ``503 machine_unavailable``
    - ``MachineConfigError`` -> ``400 machine_config_error``
    - ``SnapshotError`` -> ``404`` when ``code == "snapshot_not_found"``, else ``500``
    - ``TransportdError`` -> preserves ``exc.status_code`` / ``exc.code``
    - ``FileNotFoundError`` -> ``404 not_found``
    - ``PermissionError`` -> ``403 forbidden``
    - ``ValueError`` -> ``400 invalid_request``
    - any other exception -> ``500 machine_rpc_error``
    """
    if isinstance(exc, GatewayHTTPError):
        return exc
    if isinstance(exc, MachineLostError):
        return GatewayHTTPError(410, "machine_lost", exc.message, details=exc.details)
    if isinstance(exc, MachineUnavailableError):
        return GatewayHTTPError(503, "machine_unavailable", exc.message, details=exc.details)
    if isinstance(exc, MachineConfigError):
        return GatewayHTTPError(400, "machine_config_error", exc.message, details=exc.details)
    if isinstance(exc, SnapshotError):
        status = 404 if exc.code == "snapshot_not_found" else 500
        return GatewayHTTPError(status, exc.code, exc.message, details=exc.details)
    if isinstance(exc, TransportdError):
        return GatewayHTTPError(exc.status_code, exc.code, exc.message, details=exc.details)
    if isinstance(exc, FileNotFoundError):
        return GatewayHTTPError(404, "not_found", str(exc))
    if isinstance(exc, PermissionError):
        return GatewayHTTPError(403, "forbidden", str(exc))
    if isinstance(exc, ValueError):
        return GatewayHTTPError(400, "invalid_request", str(exc))
    return GatewayHTTPError(500, "machine_rpc_error", str(exc))


def _req_str(payload: Mapping[str, Any], key: str) -> str:
    if key not in payload or payload[key] is None:
        raise GatewayHTTPError(400, "invalid_request", f"Missing required field '{key}'")
    return str(payload[key])


def _req_int(payload: Mapping[str, Any], key: str) -> int:
    if key not in payload or payload[key] is None:
        raise GatewayHTTPError(400, "invalid_request", f"Missing required field '{key}'")
    val = payload[key]
    if isinstance(val, bool):
        raise GatewayHTTPError(400, "invalid_request", f"Field '{key}' must be an integer")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise GatewayHTTPError(
            400, "invalid_request", f"Field '{key}' must be an integer"
        ) from exc


# ---------------------------------------------------------------------------
# Path-Contained Local Workspace Fallback Helpers (no symlinks / no traversal)
# ---------------------------------------------------------------------------


def _resolve_contained_local_path(
    workspace_dir: str,
    rel_path: str,
    *,
    allow_root: bool = False,
) -> Path:
    """Resolve ``rel_path`` strictly inside ``workspace_dir``, rejecting traversal & symlinks."""
    ws_root = Path(workspace_dir).resolve()
    if not ws_root.is_dir():
        raise MachineLostError(
            f"Local machine workspace '{workspace_dir}' no longer exists",
            details={"workspace_dir": workspace_dir},
        )
    if "\x00" in rel_path or "\\" in rel_path:
        raise GatewayHTTPError(403, "path_traversal", f"Forbidden characters in path: {rel_path!r}")
    if rel_path.startswith("/"):
        raise GatewayHTTPError(403, "path_traversal", f"Absolute path is forbidden: {rel_path!r}")

    cleaned = rel_path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if cleaned in ("", "."):
        if allow_root:
            return ws_root
        raise GatewayHTTPError(400, "invalid_path", "File path must not be empty or '.'")

    segments = cleaned.split("/")
    current = ws_root
    for seg in segments:
        if seg in ("", ".", ".."):
            raise GatewayHTTPError(
                403, "path_traversal", f"Path traversal segment forbidden: {rel_path!r}"
            )
        current = current / seg
        try:
            st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode):
                raise GatewayHTTPError(
                    403,
                    "path_traversal",
                    f"Symlink traversal forbidden at '{seg}' in path '{rel_path}'",
                )
        except FileNotFoundError:
            pass

    resolved = current.resolve()
    if not resolved.is_relative_to(ws_root):
        raise GatewayHTTPError(
            403, "path_traversal", f"Resolved path escapes workspace root: {rel_path!r}"
        )
    return resolved


def _local_list_files_sync(workspace_dir: str, rel_path: str) -> dict[str, Any]:
    target = _resolve_contained_local_path(workspace_dir, rel_path, allow_root=True)
    ws_root = Path(workspace_dir).resolve()
    if not target.exists():
        raise GatewayHTTPError(404, "not_found", f"Directory '{rel_path}' not found")
    if not target.is_dir():
        raise GatewayHTTPError(400, "not_a_directory", f"Path '{rel_path}' is not a directory")
    entries: list[dict[str, Any]] = []
    for child in sorted(target.iterdir(), key=lambda p: p.name):
        st = os.lstat(child)
        if stat.S_ISLNK(st.st_mode):
            continue
        rel = child.relative_to(ws_root).as_posix()
        entries.append(
            {
                "name": child.name,
                "path": rel,
                "is_dir": stat.S_ISDIR(st.st_mode),
                "size": st.st_size,
                "mode": oct(stat.S_IMODE(st.st_mode)),
                "mod_time": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
            }
        )
    return {"path": rel_path, "entries": entries}


def _local_read_file_sync(
    workspace_dir: str,
    rel_path: str,
    *,
    offset: int | None,
    limit: int | None,
) -> dict[str, Any]:
    target = _resolve_contained_local_path(workspace_dir, rel_path, allow_root=False)
    if not target.exists():
        raise GatewayHTTPError(404, "not_found", f"File '{rel_path}' not found")
    if not target.is_file():
        raise GatewayHTTPError(400, "not_a_file", f"Path '{rel_path}' is not a regular file")
    raw = target.read_bytes()
    total_size = len(raw)
    start = max(0, offset or 0)
    sliced = raw[start:] if limit is None else raw[start : start + max(0, limit)]
    truncated = (start + len(sliced)) < total_size
    return {
        "path": rel_path,
        "content": sliced.decode("utf-8", errors="replace"),
        "size": total_size,
        "truncated": truncated,
    }


def _local_write_bytes_sync(
    workspace_dir: str,
    rel_path: str,
    data: bytes,
    *,
    create_dirs: bool,
) -> dict[str, Any]:
    target = _resolve_contained_local_path(workspace_dir, rel_path, allow_root=False)
    ws_root = Path(workspace_dir).resolve()
    if create_dirs:
        target.parent.mkdir(parents=True, exist_ok=True)
    elif not target.parent.is_dir():
        raise GatewayHTTPError(
            404, "not_found", f"Parent directory for '{rel_path}' does not exist"
        )
    if not target.parent.resolve().is_relative_to(ws_root):
        raise GatewayHTTPError(403, "path_traversal", "Parent directory escapes workspace root")
    if target.is_dir():
        raise GatewayHTTPError(400, "is_a_directory", f"Path '{rel_path}' is a directory")

    write_bytes_atomic(target, data, prefix=".tmp-va-", fsync=True)
    return {"path": rel_path, "bytes_written": len(data)}


def _local_download_file_sync(
    workspace_dir: str,
    rel_path: str,
    *,
    max_binary_bytes: int,
) -> dict[str, Any]:
    target = _resolve_contained_local_path(workspace_dir, rel_path, allow_root=False)
    if not target.exists():
        raise GatewayHTTPError(404, "not_found", f"File '{rel_path}' not found")
    if not target.is_file():
        raise GatewayHTTPError(400, "not_a_file", f"Path '{rel_path}' is not a regular file")
    size = target.stat().st_size
    if size > max_binary_bytes:
        raise GatewayHTTPError(
            413,
            "payload_too_large",
            f"File '{rel_path}' exceeds max_binary_bytes ({max_binary_bytes} bytes)",
            details={"size": size, "max_binary_bytes": max_binary_bytes},
        )
    data = target.read_bytes()
    guessed_mime, _ = mimetypes.guess_type(target.name)
    return {
        "content": data,
        "content_type": guessed_mime or "application/octet-stream",
        "content_disposition": f'attachment; filename="{target.name}"',
    }


def _delete_local_snapshot_blob_sync(store: LocalFsArtifactStore, snapshot_id: str) -> bool:
    artifact_id = snapshot_id.removeprefix("artifact://").strip()
    if (
        not artifact_id
        or artifact_id in (".", "..")
        or "/" in artifact_id
        or "\\" in artifact_id
        or "\x00" in artifact_id
    ):
        raise GatewayHTTPError(400, "invalid_snapshot_id", f"Invalid snapshot_id: {snapshot_id!r}")
    root = store.root_dir
    if not root.is_dir():
        return False
    deleted = False
    for ns_dir in sorted(root.iterdir()):
        if not ns_dir.is_dir() or ns_dir.name.startswith(".purging-"):
            continue
        for rg_dir in sorted(ns_dir.iterdir()):
            if not rg_dir.is_dir() or rg_dir.name.startswith(".purging-"):
                continue
            blob_path = (rg_dir / artifact_id).resolve()
            if not blob_path.is_relative_to(root):
                continue
            if blob_path.is_file():
                blob_path.unlink(missing_ok=True)
                meta_path = blob_path.with_name(f"{blob_path.name}.meta.json")
                meta_path.unlink(missing_ok=True)
                deleted = True
    return deleted


# ---------------------------------------------------------------------------
# LocalMachineCommandDispatcher
# ---------------------------------------------------------------------------


class LocalMachineCommandDispatcher:
    """Worker-side ``MachineCommandDispatcher`` backed by ``MachineBackendRegistry``.

    Executes all 11 ``MachineRpcMethod`` commands directly against registered
    ``MachineBackend`` instances, ``KeepAwakeManager``, ``PortableSnapshotBackend``,
    ``TransportdControlClient``, and ``ArtifactStore``.

    Contracts, constraints & fallback rules:
    - **File operations** (``list_files``, ``read_file``, ``write_file``,
      ``upload_file``, ``download_file``): use ``TransportdControlClient`` when
      ``backend.get_control_endpoint(handle)`` succeeds; for ``backend_type == "local"``
      machines without a running ``transportd`` binary (``MachineConfigError`` or
      ``MachineUnavailableError``), transparently fall back to path-contained local
      workspace I/O rejecting absolute paths, ``..``, and symlinks.
    - **Binary size cap**: ``upload_file`` and ``download_file`` enforce
      ``max_binary_bytes`` (default 16 MiB), returning ``413 payload_too_large``.
    - **Keep-awake leases**: TTL clamping is delegated to ``KeepAwakeManager``.
      When ``create_machine`` registers a keep-awake lease under an internally
      generated ``machine_id``, ``_lease_key_by_ref`` records the mapping so
      subsequent ``keep_awake(0)`` / ``retire_machine`` calls cancel the exact
      lease even if the Gateway persisted a different DB ``machine_id``.
    - **``create_machine(options=...)`` recognized keys**:
      ``machine_id`` (optional pre-allocated ID), ``sandbox_spec`` (mapping),
      and ``labels`` (``Mapping[str, str]``).
    - **Protocol-compatibility parameters currently ignored**:
      - ``access_mode`` in ``create_machine`` (enforced at mount/control-plane layer).
      - ``content_type`` / ``content_disposition`` in ``upload_file`` (MIME type is
        inferred on download from path extension).
      - ``backend_type`` in ``delete_snapshot`` (portable snapshots live in
        ``ArtifactStore`` regardless of backend type; per-object deletion is
        implemented for ``LocalFsArtifactStore`` and returns
        ``{"deleted": False, "supported": False}`` for other stores).
    - **Snapshots**: ``create_snapshot`` requires ``snapshot_backend`` (else ``501``)
      and a local ``workspace_dir`` on the ``MachineHandle``.
    - **Error mapping**: all methods translate domain exceptions via
      ``_map_domain_error`` into ``GatewayHTTPError``.
    """

    def __init__(
        self,
        *,
        registry: MachineBackendRegistry,
        keep_awake_manager: KeepAwakeManager,
        snapshot_backend: PortableSnapshotBackend | None = None,
        artifact_store: ArtifactStore | None = None,
        database: Database | None = None,
        max_binary_bytes: int = _DEFAULT_MAX_BINARY_BYTES,
    ) -> None:
        self._registry = registry
        self._keep_awake_manager = keep_awake_manager
        self._snapshot_backend = snapshot_backend
        self._artifact_store = artifact_store
        self._database = database
        self._max_binary_bytes = max(1, max_binary_bytes)
        self._lease_key_by_ref: dict[str, str] = {}

    async def _run_mapped(self, coro: Awaitable[_T]) -> _T:
        try:
            return await coro
        except Exception as exc:
            raise _map_domain_error(exc) from exc

    async def _lookup_machine_scope(self, machine_id: str) -> tuple[str, str]:
        if self._database is None:
            return "default", "default"
        try:
            async with self._database.session() as session:
                row = (
                    await session.execute(
                        select(col(Machine.namespace), col(Machine.resource_group_id)).where(
                            col(Machine.machine_id) == machine_id
                        )
                    )
                ).one_or_none()
                if row is not None:
                    return row[0], row[1]
        except Exception:
            logger.debug("Failed to look up machine scope for %s; using default", machine_id)
        return "default", "default"

    async def _resolve_backend_and_handle(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
    ) -> tuple[MachineBackend, MachineHandle]:
        namespace, rg_id = await self._lookup_machine_scope(machine_id)
        backend = self._registry.get(backend_type)
        handle = MachineHandle.from_machine_ref(
            machine_ref,
            machine_id=machine_id,
            backend_type=backend_type,
            namespace=namespace,
            resource_group_id=rg_id,
        )
        return backend, handle

    async def _try_control_endpoint(
        self, backend: MachineBackend, handle: MachineHandle
    ) -> ControlEndpoint | None:
        try:
            return await backend.get_control_endpoint(handle)
        except (MachineConfigError, MachineUnavailableError):
            if handle.backend_type == "local" and handle.local_layout:
                return None
            raise

    def _require_local_workspace(self, handle: MachineHandle) -> str:
        if not handle.local_layout or "workspace_dir" not in handle.local_layout:
            raise MachineConfigError(
                f"Machine '{handle.machine_id}' ({handle.backend_type}) has neither a "
                "transportd ControlEndpoint nor a local workspace_dir"
            )
        return handle.local_layout["workspace_dir"]

    async def _run_file_op(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        remote_op: Callable[[TransportdControlClient], Awaitable[dict[str, Any]]],
        local_op: Callable[[str], dict[str, Any]],
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
            endpoint = await self._try_control_endpoint(backend, handle)
            if endpoint is not None:
                async with TransportdControlClient(endpoint) as td:
                    return await remote_op(td)
            workspace_dir = self._require_local_workspace(handle)
            return await anyio.to_thread.run_sync(local_op, workspace_dir)

        return await self._run_mapped(_impl())

    async def _cancel_lease_for_machine(self, machine_id: str, machine_ref: str) -> None:
        await self._keep_awake_manager.cancel(machine_id)
        prior_key = self._lease_key_by_ref.pop(machine_ref, None)
        if prior_key and prior_key != machine_id:
            await self._keep_awake_manager.cancel(prior_key)

    async def _update_keep_awake_lease(
        self,
        *,
        backend: MachineBackend,
        handle: MachineHandle,
        machine_id: str,
        machine_ref: str,
        requested_ttl_seconds: int,
    ) -> KeepAwakeState:
        prior_key = self._lease_key_by_ref.get(machine_ref)
        if prior_key and prior_key != machine_id:
            await self._keep_awake_manager.cancel(prior_key)
        effective_ttl = max(0, requested_ttl_seconds)
        state = await self._keep_awake_manager.keep_awake(
            backend, handle, requested_ttl_seconds=effective_ttl
        )
        if state.supported:
            if effective_ttl > 0:
                self._lease_key_by_ref[machine_ref] = machine_id
            else:
                self._lease_key_by_ref.pop(machine_ref, None)
        return state

    async def create_machine(
        self,
        *,
        resource_group_id: str,
        namespace: str,
        backend_type: str,
        snapshot_ref: str | None = None,
        access_mode: str = "concurrent",
        keep_awake_seconds: int | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        del access_mode

        async def _impl() -> dict[str, Any]:
            backend = self._registry.get(backend_type)
            opts = dict(options) if options is not None else {}
            machine_id = str(opts.get("machine_id") or new_id("m"))
            raw_spec = opts.get("sandbox_spec")
            sandbox_spec = dict(raw_spec) if isinstance(raw_spec, Mapping) else {}
            raw_labels = opts.get("labels")
            labels = (
                {str(k): str(v) for k, v in raw_labels.items()}
                if isinstance(raw_labels, Mapping)
                else {}
            )
            handle = await backend.create(
                MachineCreateSpec(
                    machine_id=machine_id,
                    namespace=namespace,
                    resource_group_id=resource_group_id,
                    backend_type=backend_type,
                    sandbox_spec=sandbox_spec,
                    snapshot_ref=snapshot_ref,
                    labels=labels,
                )
            )
            if (
                snapshot_ref is not None
                and self._snapshot_backend is not None
                and not backend.capabilities().supports_native_snapshot
                and handle.local_layout
                and "workspace_dir" in handle.local_layout
            ):
                try:
                    await self._snapshot_backend.restore_snapshot(
                        snapshot_ref=snapshot_ref,
                        namespace=namespace,
                        dest_dir=handle.local_layout["workspace_dir"],
                    )
                except BaseException:
                    with contextlib.suppress(Exception):
                        await backend.destroy(handle)
                    raise

            machine_ref = handle.to_machine_ref()
            awake_until_iso: str | None = None
            if keep_awake_seconds is not None and keep_awake_seconds > 0:
                ka_state = await self._update_keep_awake_lease(
                    backend=backend,
                    handle=handle,
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    requested_ttl_seconds=keep_awake_seconds,
                )
                if ka_state.awake_until is not None:
                    awake_until_iso = ka_state.awake_until.isoformat()

            return {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "base_snapshot_id": snapshot_ref,
                "awake_until": awake_until_iso,
            }

        return await self._run_mapped(_impl())

    async def exec_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        cmd: str | list[str],
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        keep_awake_seconds: int | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
            res = await backend.exec(
                handle,
                cmd,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                shell=isinstance(cmd, str),
            )
            out: dict[str, Any] = {
                "exit_code": res.exit_code,
                "stdout": res.stdout.decode("utf-8", errors="replace"),
                "stderr": res.stderr.decode("utf-8", errors="replace"),
                "timed_out": res.timed_out,
                "truncated": res.truncated,
            }
            if keep_awake_seconds is not None:
                ka_state = await self._update_keep_awake_lease(
                    backend=backend,
                    handle=handle,
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    requested_ttl_seconds=keep_awake_seconds,
                )
                if ka_state.supported:
                    out["awake_until"] = (
                        ka_state.awake_until.isoformat() if ka_state.awake_until else None
                    )
            return out

        return await self._run_mapped(_impl())

    async def list_files(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str = ".",
    ) -> dict[str, Any]:
        async def _remote(td: TransportdControlClient) -> dict[str, Any]:
            entries = await td.list_files(path)
            return {
                "path": path,
                "entries": [
                    {
                        "name": e.name,
                        "path": e.path,
                        "is_dir": e.is_dir,
                        "size": e.size,
                        "mode": e.mode,
                        "mod_time": e.mod_time,
                    }
                    for e in entries
                ],
            }

        return await self._run_file_op(
            machine_id=machine_id,
            machine_ref=machine_ref,
            backend_type=backend_type,
            remote_op=_remote,
            local_op=functools.partial(_local_list_files_sync, rel_path=path),
        )

    async def read_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        async def _remote(td: TransportdControlClient) -> dict[str, Any]:
            data = await td.read_file(path, offset=offset or 0, limit=limit)
            return {
                "path": path,
                "content": data.decode("utf-8", errors="replace"),
                "size": len(data),
                "truncated": False,
            }

        return await self._run_file_op(
            machine_id=machine_id,
            machine_ref=machine_ref,
            backend_type=backend_type,
            remote_op=_remote,
            local_op=functools.partial(
                _local_read_file_sync, rel_path=path, offset=offset, limit=limit
            ),
        )

    async def write_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        content: str,
        create_dirs: bool = True,
    ) -> dict[str, Any]:
        raw_bytes = content.encode("utf-8")

        async def _remote(td: TransportdControlClient) -> dict[str, Any]:
            res = await td.write_file(path, raw_bytes, mkdir=create_dirs)
            return {"path": res.path, "bytes_written": res.bytes_written}

        return await self._run_file_op(
            machine_id=machine_id,
            machine_ref=machine_ref,
            backend_type=backend_type,
            remote_op=_remote,
            local_op=functools.partial(
                _local_write_bytes_sync, rel_path=path, data=raw_bytes, create_dirs=create_dirs
            ),
        )

    async def upload_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        content: bytes,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> dict[str, Any]:
        del content_type, content_disposition
        if len(content) > self._max_binary_bytes:
            raise GatewayHTTPError(
                413,
                "payload_too_large",
                f"Upload exceeds max_binary_bytes ({self._max_binary_bytes} bytes)",
                details={"size": len(content), "max_binary_bytes": self._max_binary_bytes},
            )

        async def _remote(td: TransportdControlClient) -> dict[str, Any]:
            res = await td.upload_file(path, content, mkdir=True, multipart=True)
            return {"path": res.path, "bytes_written": res.bytes_written}

        return await self._run_file_op(
            machine_id=machine_id,
            machine_ref=machine_ref,
            backend_type=backend_type,
            remote_op=_remote,
            local_op=functools.partial(
                _local_write_bytes_sync, rel_path=path, data=content, create_dirs=True
            ),
        )

    async def download_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
    ) -> dict[str, Any]:
        async def _remote(td: TransportdControlClient) -> dict[str, Any]:
            chunks: list[bytes] = []
            total = 0
            async for chunk in td.download_file(path):
                total += len(chunk)
                if total > self._max_binary_bytes:
                    raise GatewayHTTPError(
                        413,
                        "payload_too_large",
                        f"Download exceeds max_binary_bytes ({self._max_binary_bytes} bytes)",
                        details={"size": total, "max_binary_bytes": self._max_binary_bytes},
                    )
                chunks.append(chunk)
            filename = Path(path).name or "download.bin"
            guessed, _ = mimetypes.guess_type(filename)
            return {
                "content": b"".join(chunks),
                "content_type": guessed or "application/octet-stream",
                "content_disposition": f'attachment; filename="{filename}"',
            }

        return await self._run_file_op(
            machine_id=machine_id,
            machine_ref=machine_ref,
            backend_type=backend_type,
            remote_op=_remote,
            local_op=functools.partial(
                _local_download_file_sync,
                rel_path=path,
                max_binary_bytes=self._max_binary_bytes,
            ),
        )

    async def keep_awake(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        duration_seconds: int,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
            state = await self._update_keep_awake_lease(
                backend=backend,
                handle=handle,
                machine_id=machine_id,
                machine_ref=machine_ref,
                requested_ttl_seconds=duration_seconds,
            )
            return {
                "supported": state.supported,
                "awake_until": state.awake_until.isoformat() if state.awake_until else None,
                "effective_ttl_seconds": state.effective_ttl_seconds,
                "reason": state.reason,
            }

        return await self._run_mapped(_impl())

    async def create_snapshot(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._snapshot_backend is None:
            raise GatewayHTTPError(
                501, "snapshots_unavailable", "PortableSnapshotBackend is not configured"
            )
        snapshot_backend = self._snapshot_backend

        async def _impl() -> dict[str, Any]:
            _backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
            workspace_dir = self._require_local_workspace(handle)
            labels: dict[str, str] = {}
            if label:
                labels["label"] = label
            if isinstance(metadata, Mapping):
                for k, v in metadata.items():
                    labels[k] = str(v)
            meta = await snapshot_backend.create_snapshot(
                source_dir=workspace_dir,
                namespace=handle.namespace,
                resource_group_id=handle.resource_group_id,
                machine_id=machine_id,
                labels=labels,
            )
            return {
                "snapshot_id": meta.snapshot_ref,
                "snapshot_ref": meta.snapshot_ref,
                "machine_id": machine_id,
                "namespace": meta.namespace,
                "resource_group_id": meta.resource_group_id,
                "size_bytes": meta.size_bytes,
                "sha256": meta.sha256,
                "file_count": meta.file_count,
                "excluded_count": meta.excluded_count,
                "created_at": meta.created_at,
                "labels": dict(meta.labels),
            }

        return await self._run_mapped(_impl())

    async def delete_snapshot(
        self,
        *,
        snapshot_id: str,
        backend_type: str | None = None,
    ) -> dict[str, Any]:
        del backend_type
        if isinstance(self._artifact_store, LocalFsArtifactStore):
            store = self._artifact_store
            deleted = await self._run_mapped(
                anyio.to_thread.run_sync(_delete_local_snapshot_blob_sync, store, snapshot_id)
            )
            if not deleted:
                raise GatewayHTTPError(
                    404,
                    "snapshot_not_found",
                    f"Snapshot '{snapshot_id}' not found",
                    details={"snapshot_id": snapshot_id},
                )
            return {"snapshot_id": snapshot_id, "deleted": True}

        return {
            "snapshot_id": snapshot_id,
            "deleted": False,
            "supported": False,
            "reason": "per_object_delete_unsupported",
        }

    async def retire_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            await self._cancel_lease_for_machine(machine_id, machine_ref)
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
            await backend.destroy(handle)
            return {"machine_id": machine_id, "destroyed": True}

        return await self._run_mapped(_impl())


# ---------------------------------------------------------------------------
# MachineRpcWorker (Redis BLPOP Consumer -> LocalMachineCommandDispatcher)
# ---------------------------------------------------------------------------


class MachineRpcWorker:
    """Portless Redis ``BLPOP`` consumer serving Gateway Direct Machine RPC requests.

    Concurrency & lifecycle contract:
    - Acquires a permit from ``asyncio.Semaphore(max_concurrency)`` BEFORE calling
      ``BLPOP`` so saturated Workers never hoard queued RPC requests from peer
      replicas and graceful ``stop()`` never drops an already-popped request.
    - Reads ``request_queue`` with a bounded ``BLPOP`` timeout so ``stop()``
      exits promptly without leaking background tasks.
    - Translates base64 wire fields for ``upload_file`` and ``download_file``
      to match ``RedisMachineCommandDispatcher`` verbatim.
    """

    def __init__(
        self,
        *,
        redis: RedisClient,
        dispatcher: LocalMachineCommandDispatcher,
        request_queue: str = MACHINE_RPC_REQUEST_QUEUE,
        max_concurrency: int = 8,
        reply_ttl_seconds: int = _DEFAULT_REPLY_TTL_SECONDS,
        blpop_timeout_seconds: float = 1.0,
    ) -> None:
        self._redis = redis
        self._dispatcher = dispatcher
        self._request_queue = request_queue
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._reply_ttl_seconds = max(1, reply_ttl_seconds)
        self._blpop_timeout = max(0.05, blpop_timeout_seconds)
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[None]] = set()
        self._handlers: dict[str, Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]] = {
            "create_machine": self._rpc_create_machine,
            "exec_machine": self._rpc_exec_machine,
            "list_files": self._rpc_list_files,
            "read_file": self._rpc_read_file,
            "write_file": self._rpc_write_file,
            "upload_file": self._rpc_upload_file,
            "download_file": self._rpc_download_file,
            "keep_awake": self._rpc_keep_awake,
            "create_snapshot": self._rpc_create_snapshot,
            "delete_snapshot": self._rpc_delete_snapshot,
            "retire_machine": self._rpc_retire_machine,
        }

    def start(self) -> None:
        """Start the background ``BLPOP`` consumer loop."""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._run_loop(), name="voltagent-machine-rpc")

    async def stop(self) -> None:
        """Stop consuming new RPC requests and wait for in-flight dispatches to complete."""
        self._stop_event.set()
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        self._loop_task = None
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
            self._inflight.clear()

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._semaphore.acquire()
            if self._stop_event.is_set():
                self._semaphore.release()
                break
            try:
                popped = await self._redis.raw.blpop(  # type: ignore[misc]
                    [self._request_queue], timeout=self._blpop_timeout
                )
            except asyncio.CancelledError:
                self._semaphore.release()
                raise
            except Exception:
                self._semaphore.release()
                logger.warning("MachineRpcWorker BLPOP error; backing off briefly", exc_info=True)
                await asyncio.sleep(0.5)
                continue

            if popped is None:
                self._semaphore.release()
                continue
            _, raw_payload = popped
            task = asyncio.create_task(
                self._handle_raw_request(raw_payload),
                name="voltagent-machine-rpc-call",
            )
            self._inflight.add(task)
            task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._inflight.discard(task)
        self._semaphore.release()

    async def handle_request(self, req: MachineRpcRequest) -> MachineRpcResponse:
        """Execute a decoded ``MachineRpcRequest`` and return a ``MachineRpcResponse``."""
        try:
            result = await self._dispatch_method(req.method, req.payload)
            return MachineRpcResponse(request_id=req.request_id, ok=True, result=result)
        except GatewayHTTPError as exc:
            return MachineRpcResponse(
                request_id=req.request_id,
                ok=False,
                error=MachineRpcError(
                    status_code=exc.status_code,
                    code=exc.code,
                    message=exc.message,
                    details=exc.details,
                ),
            )
        except Exception as exc:
            logger.exception("Unhandled error in MachineRpcWorker method '%s'", req.method)
            return MachineRpcResponse(
                request_id=req.request_id,
                ok=False,
                error=MachineRpcError(
                    status_code=500,
                    code="machine_rpc_internal_error",
                    message=str(exc),
                ),
            )

    async def _handle_raw_request(self, raw_payload: str | bytes) -> None:
        try:
            req = MachineRpcRequest.from_json(raw_payload)
        except Exception:
            logger.warning("Skipping malformed MachineRpcRequest payload")
            return
        response = await self.handle_request(req)
        reply_key = machine_rpc_reply_key(req.request_id)
        try:
            await self._redis.raw.rpush(reply_key, response.to_json())  # type: ignore[misc]
            await self._redis.raw.expire(reply_key, self._reply_ttl_seconds)
        except Exception:
            logger.warning("Failed to push MachineRpcResponse to %s", reply_key, exc_info=True)

    async def _dispatch_method(self, method: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        handler = self._handlers.get(method)
        if handler is None:
            raise GatewayHTTPError(
                400, "unknown_rpc_method", f"Unsupported machine RPC method '{method}'"
            )
        return await handler(payload)

    async def _rpc_create_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.create_machine(
            resource_group_id=_req_str(p, "resource_group_id"),
            namespace=_req_str(p, "namespace"),
            backend_type=_req_str(p, "backend_type"),
            snapshot_ref=p.get("snapshot_ref"),
            access_mode=str(p.get("access_mode") or "concurrent"),
            keep_awake_seconds=p.get("keep_awake_seconds"),
            options=p.get("options"),
        )

    async def _rpc_exec_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        if "cmd" not in p or p["cmd"] is None:
            raise GatewayHTTPError(400, "invalid_request", "Missing required field 'cmd'")
        return await self._dispatcher.exec_machine(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            cmd=p["cmd"],
            cwd=p.get("cwd"),
            env=p.get("env"),
            timeout_seconds=p.get("timeout_seconds"),
            keep_awake_seconds=p.get("keep_awake_seconds"),
        )

    async def _rpc_list_files(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.list_files(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            path=str(p.get("path") or "."),
        )

    async def _rpc_read_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.read_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            path=_req_str(p, "path"),
            offset=p.get("offset"),
            limit=p.get("limit"),
        )

    async def _rpc_write_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.write_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            path=_req_str(p, "path"),
            content=_req_str(p, "content"),
            create_dirs=bool(p.get("create_dirs", True)),
        )

    async def _rpc_upload_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        raw_b64 = p.get("content_b64")
        if not isinstance(raw_b64, str):
            raise GatewayHTTPError(400, "invalid_request", "upload_file requires 'content_b64'")
        try:
            raw_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except ValueError as exc:
            raise GatewayHTTPError(
                400, "invalid_request", f"Invalid base64 payload: {exc}"
            ) from exc
        return await self._dispatcher.upload_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            path=_req_str(p, "path"),
            content=raw_bytes,
            content_type=p.get("content_type"),
            content_disposition=p.get("content_disposition"),
        )

    async def _rpc_download_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        downloaded = await self._dispatcher.download_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            path=_req_str(p, "path"),
        )
        raw_bytes = downloaded["content"]
        return {
            "content_b64": base64.b64encode(bytes(raw_bytes)).decode("ascii"),
            "content_type": downloaded.get("content_type"),
            "content_disposition": downloaded.get("content_disposition"),
        }

    async def _rpc_keep_awake(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.keep_awake(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            duration_seconds=_req_int(p, "duration_seconds"),
        )

    async def _rpc_create_snapshot(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.create_snapshot(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            label=p.get("label"),
            metadata=p.get("metadata"),
        )

    async def _rpc_delete_snapshot(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.delete_snapshot(
            snapshot_id=_req_str(p, "snapshot_id"),
            backend_type=p.get("backend_type"),
        )

    async def _rpc_retire_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.retire_machine(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
        )


__all__ = [
    "LocalMachineCommandDispatcher",
    "MachineRpcWorker",
]
