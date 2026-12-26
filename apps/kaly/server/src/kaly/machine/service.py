"""Direct Tier-1 OpenSOL ``MachineService`` shared by ``kaly-gateway`` and ``kaly-worker``.

Replaces Redis Machine RPC completely (Design 04 §2, Design 05 §1.2, D5):
- Both ``kaly-gateway`` (for synchronous Direct Machine APIs) and ``kaly-worker``
  (for Agent tool calls and maintenance GC) invoke ``MachineService`` directly
  over ``MachineBackendRegistry`` / ``OpenSolMachineRuntime``,
  ``KeepAwakeManager``, ``PortableSnapshotBackend``, and ``ArtifactStore``.
- Zero Redis RPC queues or binary file transport through Redis.
- Pure domain exception model (raises ``MachineError`` subclasses; callers
  translate to HTTP or tool errors at their boundary).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from kaly.spi.protocols import ArtifactStore
from kaly.storage.ids import new_id
from kaly.storage.models import Machine

from .backend import (
    VALID_FORK_FIDELITIES,
    VALID_OWNERSHIP_MODES,
    VALID_REQUESTED_FORK_FIDELITIES,
    ExecResult,
    ForkFidelity,
    ForkResult,
    LogicalSnapshotResult,
    MachineBackend,
    MachineBackendProfile,
    MachineConfigError,
    MachineCreateSpec,
    MachineError,
    MachineHandle,
    MachineOwnershipMode,
    MachineSource,
    MachineSourceFromMachine,
    MachineSourceFromSnapshot,
    MachineUnsupportedError,
    RequestedForkFidelity,
)
from .keepalive import KeepAwakeManager, KeepAwakeState
from .registry import MachineBackendRegistry
from .snapshots import PortableSnapshotBackend

logger = logging.getLogger(__name__)

ProcessAction = Literal[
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
]


def machine_handle_from_row(machine: Machine) -> MachineHandle:
    """Build a ``MachineHandle`` from a persisted ``Machine`` ORM row."""
    ownership: MachineOwnershipMode = (
        "attached" if machine.ownership_mode == "attached" else "managed"
    )
    return MachineHandle.from_machine_ref(
        machine.machine_ref,
        machine_id=machine.machine_id,
        backend_type=machine.backend_type,
        namespace=machine.namespace,
        resource_group_id=machine.resource_group_id,
        ownership_mode=ownership,
    )


def _normalize_ownership(raw: str | None) -> MachineOwnershipMode:
    if raw is None:
        return "managed"
    cleaned = raw.strip().lower()
    if cleaned not in VALID_OWNERSHIP_MODES:
        raise MachineConfigError(f"Unsupported ownership_mode {raw!r}")
    return cleaned  # type: ignore[return-value]


def _normalize_fidelity(raw: str | None) -> RequestedForkFidelity:
    if raw is None:
        return "auto"
    cleaned = raw.strip().lower()
    if cleaned not in VALID_REQUESTED_FORK_FIDELITIES:
        raise MachineConfigError(f"Unsupported fork/snapshot fidelity {raw!r}")
    return cleaned  # type: ignore[return-value]


def _parse_iso_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _iso_or_none(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _decode_bytes(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    return raw.decode("utf-8", errors="replace")


class MachineService:
    """Direct in-process Machine execution & lifecycle service over Tier-1 OpenSOL."""

    def __init__(
        self,
        *,
        registry: MachineBackendRegistry,
        keep_awake_manager: KeepAwakeManager,
        snapshot_backend: PortableSnapshotBackend | None = None,
        artifact_store: ArtifactStore | None = None,
        max_keep_awake_seconds: int = 3600,
    ) -> None:
        self._registry = registry
        self._keep_awake = keep_awake_manager
        self._snapshot_backend = snapshot_backend
        self._artifact_store = artifact_store
        self._max_keep_awake_seconds = max(1, max_keep_awake_seconds)

    @property
    def registry(self) -> MachineBackendRegistry:
        return self._registry

    @property
    def keep_awake_manager(self) -> KeepAwakeManager:
        return self._keep_awake

    @property
    def snapshot_backend(self) -> PortableSnapshotBackend | None:
        return self._snapshot_backend

    def list_backends(self) -> list[dict[str, Any]]:
        """List discovered OpenSOL & registered custom Machine backends."""
        return self._registry.list_backends()

    def _get_backend(self, backend_type: str) -> MachineBackend:
        return self._registry.get(backend_type)

    def _maybe_build_inline_profile(
        self,
        backend_type: str,
        ownership_mode: MachineOwnershipMode,
        options: Mapping[str, Any] | None,
    ) -> MachineBackendProfile | None:
        """Build/register an ephemeral OpenSOL profile from inline ``options`` if provided."""
        if not options:
            return None
        raw_profile = options.get("profile")
        if isinstance(raw_profile, MachineBackendProfile):
            profile = raw_profile
        elif isinstance(raw_profile, Mapping):
            profile_map = dict(raw_profile)
            profile_map.setdefault("backend", backend_type)
            profile_map.setdefault("ownership_mode", ownership_mode)
            profile = MachineBackendProfile.from_dict(profile_map)
        elif isinstance(options.get("opensol_config") or options.get("backend_config"), Mapping):
            raw_cfg = options.get("opensol_config") or options.get("backend_config")
            assert isinstance(raw_cfg, Mapping)
            profile_id = str(options.get("profile_id") or new_id("mprof"))
            sandbox_spec = options.get("sandbox_spec") or options.get("default_sandbox_spec")
            conn_cfg = options.get("opensol_connection_config")
            pm_cfg = options.get("opensol_process_manager_config")
            profile = MachineBackendProfile(
                profile_id=profile_id,
                backend=backend_type,
                ownership_mode=ownership_mode,
                opensol_config=dict(raw_cfg),
                default_sandbox_spec=(
                    dict(sandbox_spec) if isinstance(sandbox_spec, Mapping) else {}
                ),
                opensol_connection_config=(
                    dict(conn_cfg) if isinstance(conn_cfg, Mapping) else None
                ),
                opensol_process_manager_config=(
                    dict(pm_cfg) if isinstance(pm_cfg, Mapping) else None
                ),
            )
        else:
            return None

        if self._registry.opensol_runtime is not None:
            self._registry.opensol_runtime.register_profile(profile)
        return profile

    def _parse_machine_source(self, raw: Mapping[str, Any] | None) -> MachineSource:
        if not isinstance(raw, Mapping):
            return None
        kind = str(raw.get("kind") or "").strip().lower()
        if kind == "machine":
            mid = str(raw.get("machine_id") or "").strip()
            if not mid:
                raise MachineConfigError("source(kind='machine') requires 'machine_id'")
            fid = _normalize_fidelity(
                str(raw["fidelity"]) if raw.get("fidelity") is not None else None
            )
            return MachineSourceFromMachine(kind="machine", machine_id=mid, fidelity=fid)
        if kind == "snapshot":
            sid = str(raw.get("snapshot_id") or "").strip()
            if not sid:
                raise MachineConfigError("source(kind='snapshot') requires 'snapshot_id'")
            return MachineSourceFromSnapshot(kind="snapshot", snapshot_id=sid)
        raise MachineConfigError(f"Unsupported Machine source kind {kind!r}")

    async def create_machine(
        self,
        *,
        resource_group_id: str,
        namespace: str,
        backend_type: str,
        ownership_mode: MachineOwnershipMode = "managed",
        source: Mapping[str, Any] | None = None,
        resolved_source: Mapping[str, Any] | None = None,
        access_mode: str = "concurrent",
        keep_awake_seconds: int | None = None,
        machine_id: str | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create (or attach) one logical Machine directly on the registered backend."""
        del access_mode
        mode = _normalize_ownership(ownership_mode)
        opts = dict(options) if options else {}
        profile = self._maybe_build_inline_profile(backend_type, mode, opts)
        mid = machine_id or str(opts.get("machine_id") or new_id("mch"))
        backend = self._get_backend(backend_type)

        parsed_source = self._parse_machine_source(source)
        resolved_snap_ref: str | None = None
        resolved_snap_fidelity: ForkFidelity | None = None
        resolved_snap_backend: str | None = None
        base_snapshot_id: str | None = None

        if isinstance(resolved_source, Mapping) and resolved_source.get("kind") == "snapshot":
            base_snapshot_id = str(resolved_source.get("snapshot_id") or "") or None
            resolved_snap_ref = str(resolved_source.get("snapshot_ref") or "") or None
            raw_fid = str(resolved_source.get("actual_fidelity") or "")
            if raw_fid in VALID_FORK_FIDELITIES:
                resolved_snap_fidelity = raw_fid  # type: ignore[assignment]
            resolved_snap_backend = str(resolved_source.get("backend_type") or "") or None

        sandbox_spec = opts.get("sandbox_spec")
        labels = opts.get("labels")
        spec = MachineCreateSpec(
            machine_id=mid,
            namespace=namespace,
            resource_group_id=resource_group_id,
            backend_type=backend_type,
            ownership_mode=mode,
            profile=profile,
            sandbox_spec=dict(sandbox_spec) if isinstance(sandbox_spec, Mapping) else {},
            source=parsed_source,
            resolved_snapshot_ref=resolved_snap_ref,
            resolved_snapshot_fidelity=resolved_snap_fidelity,
            resolved_snapshot_backend=resolved_snap_backend,
            labels={str(k): str(v) for k, v in labels.items()}
            if isinstance(labels, Mapping)
            else {},
        )
        handle = await backend.create(spec)

        awake_until: datetime | None = None
        if mode == "managed" and keep_awake_seconds is not None and keep_awake_seconds > 0:
            clamped = min(keep_awake_seconds, self._max_keep_awake_seconds)
            ka_state = await self._keep_awake.keep_awake(
                backend, handle, requested_ttl_seconds=clamped
            )
            awake_until = ka_state.awake_until

        caps = (
            handle.capabilities
            if handle.capabilities is not None
            else backend.capabilities(profile=profile, ownership_mode=mode)
        )
        return {
            "machine_id": handle.machine_id,
            "machine_ref": handle.to_machine_ref(),
            "backend_type": handle.backend_type,
            "ownership_mode": handle.ownership_mode,
            "base_snapshot_id": base_snapshot_id,
            "awake_until": _iso_or_none(awake_until),
            "capabilities": caps.to_dict(),
        }

    async def fork_machine(
        self,
        *,
        source_machine: Machine,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: RequestedForkFidelity = "auto",
        keep_awake_seconds: int | None = None,
        target_machine_id: str | None = None,
    ) -> dict[str, Any]:
        """Live-fork an active managed Machine into a new mutable child Machine."""
        if source_machine.ownership_mode == "attached":
            raise MachineUnsupportedError(
                f"Attached machine '{source_machine.machine_id}' cannot be forked",
                details={"machine_id": source_machine.machine_id},
            )
        req_fidelity = _normalize_fidelity(fidelity)
        src_handle = machine_handle_from_row(source_machine)
        backend = self._get_backend(source_machine.backend_type)
        fork_fn = getattr(backend, "fork_machine", None)
        if not callable(fork_fn):
            raise MachineUnsupportedError(
                f"Backend '{source_machine.backend_type}' does not support live fork",
                details={"backend_type": source_machine.backend_type},
            )

        child_id = target_machine_id or new_id("mch")
        fork_res: ForkResult = await fork_fn(
            src_handle,
            target_machine_id=child_id,
            target_resource_group_id=target_resource_group_id,
            target_namespace=target_namespace,
            fidelity=req_fidelity,
        )

        awake_until: datetime | None = None
        if keep_awake_seconds is not None and keep_awake_seconds > 0:
            clamped = min(keep_awake_seconds, self._max_keep_awake_seconds)
            ka_state = await self._keep_awake.keep_awake(
                backend, fork_res.handle, requested_ttl_seconds=clamped
            )
            awake_until = ka_state.awake_until

        return {
            "machine_id": fork_res.handle.machine_id,
            "machine_ref": fork_res.handle.to_machine_ref(),
            "backend_type": fork_res.handle.backend_type,
            "ownership_mode": "managed",
            "actual_fidelity": fork_res.actual_fidelity,
            "awake_until": _iso_or_none(awake_until),
            "capabilities": fork_res.capabilities.to_dict(),
        }

    async def create_snapshot(
        self,
        *,
        machine: Machine,
        fidelity: RequestedForkFidelity = "auto",
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Capture an immutable logical Snapshot fork point from an active managed Machine."""
        if machine.ownership_mode == "attached":
            raise MachineUnsupportedError(
                f"Attached machine '{machine.machine_id}' does not support snapshots",
                details={"machine_id": machine.machine_id},
            )
        req_fidelity = _normalize_fidelity(fidelity)
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        snap_fn = getattr(backend, "create_snapshot", None)
        if not callable(snap_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support snapshots",
                details={"backend_type": machine.backend_type},
            )

        snap: LogicalSnapshotResult = await snap_fn(
            handle,
            fidelity=req_fidelity,
            label=label,
            metadata=metadata,
        )
        return {
            "snapshot_ref": snap.snapshot_ref,
            "actual_fidelity": snap.actual_fidelity,
            "metadata": dict(snap.metadata),
            "size_bytes": snap.size_bytes,
            "sha256": snap.sha256,
        }

    async def delete_snapshot(
        self,
        *,
        snapshot_id: str,
        snapshot_ref: str,
        backend_type: str,
        namespace: str,
        resource_group_id: str,
    ) -> dict[str, Any]:
        """Delete backing storage for an immutable Snapshot when supported."""
        del resource_group_id
        # 1. Portable tar.zst snapshot stored in ArtifactStore ("artifact://...")
        if snapshot_ref.startswith("artifact://"):
            if self._artifact_store is None:
                return {"deleted": True, "supported": True, "already_missing": True}
            delete_fn = getattr(self._artifact_store, "delete", None)
            if callable(delete_fn):
                res = await delete_fn(namespace=namespace, artifact_uri=snapshot_ref)
                return {"deleted": res if isinstance(res, bool) else True, "supported": True}
            # Local/S3 artifact stores without single-key delete still allow metadata removal
            # (or GC via purge_scope).
            return {"deleted": True, "supported": True}

        # 2. Native OpenSOL backend snapshot deletion (if backend exposes delete_snapshot)
        backend = self._get_backend(backend_type)
        del_fn = getattr(backend, "delete_snapshot", None)
        if callable(del_fn):
            res = await del_fn(snapshot_ref)
            return {
                "deleted": res if isinstance(res, bool) else True,
                "supported": True,
            }
        # Native snapshot metadata can still be unlinked cleanly if backend lacks explicit delete.
        return {"deleted": True, "supported": True, "snapshot_id": snapshot_id}

    async def exec_machine(
        self,
        *,
        machine: Machine,
        cmd: str | Sequence[str],
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        keep_awake_seconds: int | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> dict[str, Any]:
        """Execute a command via OpenSOL Layer-2 ``Connection``."""
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        shell = isinstance(cmd, str)
        res: ExecResult = await backend.exec(
            handle,
            cmd,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            shell=shell,
            max_output_bytes=max_output_bytes,
        )
        out: dict[str, Any] = {
            "exit_code": res.exit_code,
            "stdout": _decode_bytes(res.stdout),
            "stderr": _decode_bytes(res.stderr),
            "timed_out": res.timed_out,
            "truncated": res.truncated,
        }

        if machine.ownership_mode == "managed" and keep_awake_seconds is not None:
            clamped = min(max(0, keep_awake_seconds), self._max_keep_awake_seconds)
            ka: KeepAwakeState = await self._keep_awake.keep_awake(
                backend, handle, requested_ttl_seconds=clamped
            )
            out["keep_awake_supported"] = ka.supported
            if ka.supported:
                out["awake_until"] = _iso_or_none(ka.awake_until)
        return out

    async def keep_awake(
        self,
        *,
        machine: Machine,
        duration_seconds: int,
    ) -> dict[str, Any]:
        """Extend or cancel Layer-1 physical keep-awake for ``machine``."""
        if machine.ownership_mode == "attached":
            return {
                "machine_id": machine.machine_id,
                "supported": False,
                "duration_seconds": 0,
                "awake_until": None,
                "awake_until_dt": None,
                "reason": "attached_machine",
            }
        clamped = min(max(0, duration_seconds), self._max_keep_awake_seconds)
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        ka = await self._keep_awake.keep_awake(
            backend, handle, requested_ttl_seconds=clamped
        )
        return {
            "machine_id": machine.machine_id,
            "supported": ka.supported,
            "duration_seconds": ka.effective_ttl_seconds,
            "awake_until": _iso_or_none(ka.awake_until),
            "awake_until_dt": ka.awake_until,
            "reason": ka.reason,
        }

    async def read_file(
        self,
        *,
        machine: Machine,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read UTF-8 file text via OpenSOL Layer-2 ``Connection.transfer``."""
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        read_fn = getattr(backend, "transfer_read_file", None)
        if not callable(read_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support OpenSOL file transfer",
                details={"machine_id": machine.machine_id, "backend_type": machine.backend_type},
            )
        res = await read_fn(handle, path, offset=offset, limit=limit)
        return dict(res) if isinstance(res, Mapping) else {"path": path, "content": str(res)}

    async def write_file(
        self,
        *,
        machine: Machine,
        path: str,
        content: str,
        create_dirs: bool = True,
    ) -> dict[str, Any]:
        """Write UTF-8 text via OpenSOL Layer-2 ``Connection.transfer``."""
        del create_dirs
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        write_fn = getattr(backend, "transfer_write_file", None)
        if not callable(write_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support OpenSOL file transfer",
                details={"machine_id": machine.machine_id, "backend_type": machine.backend_type},
            )
        data = content.encode("utf-8")
        res = await write_fn(handle, path, data)
        return dict(res) if isinstance(res, Mapping) else {"path": path, "size_bytes": len(data)}

    async def upload_file(
        self,
        *,
        machine: Machine,
        path: str,
        content: bytes,
    ) -> dict[str, Any]:
        """Upload raw binary bytes via OpenSOL Layer-2 ``Connection.transfer``."""
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        write_fn = getattr(backend, "transfer_write_file", None)
        if not callable(write_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support OpenSOL binary file upload",
                details={"machine_id": machine.machine_id, "backend_type": machine.backend_type},
            )
        res = await write_fn(handle, path, content)
        return (
            dict(res)
            if isinstance(res, Mapping)
            else {"path": path, "size_bytes": len(content)}
        )

    async def download_file(
        self,
        *,
        machine: Machine,
        path: str,
    ) -> dict[str, Any]:
        """Download raw binary bytes via OpenSOL Layer-2 ``Connection.transfer``."""
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        download_fn = getattr(backend, "transfer_download_file", None)
        if not callable(download_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support OpenSOL binary file download",
                details={"machine_id": machine.machine_id, "backend_type": machine.backend_type},
            )
        res = await download_fn(handle, path)
        if isinstance(res, Mapping):
            return dict(res)
        if isinstance(res, (bytes, bytearray)):
            return {
                "path": path,
                "content": bytes(res),
                "content_type": "application/octet-stream",
            }
        raise MachineError(f"Unexpected transfer_download_file return type: {type(res).__name__}")

    async def process_operation(
        self,
        *,
        machine: Machine,
        action: ProcessAction,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch an OpenSOL Layer-3 ``ProcessManager`` / ``Terminal`` operation."""
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        proc_fn = getattr(backend, "process_operation", None)
        if not callable(proc_fn):
            raise MachineUnsupportedError(
                f"Backend '{machine.backend_type}' does not support Layer-3 process operations",
                details={"machine_id": machine.machine_id, "action": action},
            )
        res = await proc_fn(handle, action=action, params=params)
        return dict(res) if isinstance(res, Mapping) else {"result": res}

    async def retire_machine(self, machine: Machine) -> None:
        """Best-effort destroy (``managed``) or detach (``attached``) a Machine."""
        await self._keep_awake.cancel(machine.machine_id)
        handle = machine_handle_from_row(machine)
        backend = self._get_backend(machine.backend_type)
        if machine.ownership_mode == "attached":
            detach_fn = getattr(backend, "detach", None)
            if callable(detach_fn):
                await detach_fn(handle)
            return
        await backend.destroy(handle)

    async def retire_handle_best_effort(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: MachineOwnershipMode = "managed",
        namespace: str = "default",
        resource_group_id: str = "",
    ) -> None:
        """Best-effort cleanup for an orphan Machine handle that failed DB commit."""
        try:
            await self._keep_awake.cancel(machine_id)
            backend = self._get_backend(backend_type)
            handle = MachineHandle.from_machine_ref(
                machine_ref,
                machine_id=machine_id,
                backend_type=backend_type,
                namespace=namespace,
                resource_group_id=resource_group_id,
                ownership_mode=ownership_mode,
            )
            if ownership_mode == "attached":
                detach_fn = getattr(backend, "detach", None)
                if callable(detach_fn):
                    await detach_fn(handle)
            else:
                await backend.destroy(handle)
        except Exception:
            logger.warning(
                "Best-effort cleanup of orphan machine '%s' failed", machine_id, exc_info=True
            )

    async def apply_revocation(self, payload: Mapping[str, Any]) -> None:
        """Cancel keep-awake timers and evict pooled OpenSOL handles on revocation/tombstone."""
        raw_mids = payload.get("machine_ids")
        machine_ids: list[str] = (
            [m for m in raw_mids if isinstance(m, str) and m]
            if isinstance(raw_mids, Sequence) and not isinstance(raw_mids, (str, bytes))
            else []
        )
        single_mid = payload.get("machine_id")
        if isinstance(single_mid, str) and single_mid and single_mid not in machine_ids:
            machine_ids.append(single_mid)

        replace_before = _parse_iso_dt(payload.get("replace_before"))
        for mid in machine_ids:
            await self._keep_awake.cancel(mid, if_created_before=replace_before)

        ev_type = str(payload.get("type") or "")
        if ev_type == "keep_awake_cancel":
            return

        raw_rgs = payload.get("resource_group_ids")
        rg_ids = (
            [r for r in raw_rgs if isinstance(r, str) and r]
            if isinstance(raw_rgs, Sequence) and not isinstance(raw_rgs, (str, bytes))
            else []
        )
        ns = payload.get("namespace") if isinstance(payload.get("namespace"), str) else None
        preserve_gc = bool(payload.get("preserve_gc_profiles", False))
        self._registry.evict_credentials(
            namespace=ns,
            resource_group_ids=rg_ids or None,
            machine_ids=machine_ids or None,
            preserve_gc_profiles=preserve_gc,
        )


__all__ = ["MachineService", "ProcessAction", "machine_handle_from_row"]
