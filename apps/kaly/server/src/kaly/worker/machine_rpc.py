"""Direct Machine command execution (``LocalMachineCommandDispatcher``) and Redis RPC consumer.

Implements Design 01 §1 (LD-5), Design 04, Design 07, and Overlay §4–7:
- ``LocalMachineCommandDispatcher`` implements
  ``kaly.gateway.machine_dispatch.MachineCommandDispatcher`` directly over
  ``MachineBackendRegistry`` / ``OpenSolMachineRuntime``, ``KeepAwakeManager``,
  ``PortableSnapshotBackend``, ``MachineDaemonClient``, and ``ArtifactStore``.
- Layered file routing:
  1. Tier-2 daemon enabled -> ``MachineDaemonClient`` ``/v1/files/*`` (full ``list`` +
     ``os.Root`` containment);
  2. Daemonless + OpenSOL O4 ``transfer.file`` -> ``OpenSolMachineRuntime.transfer_*``
     (``list_files`` fails closed with ``400 unsupported``).
- ``MachineRpcWorker`` runs inside ``MODE=worker`` with zero inbound TCP ports,
  consuming ``MACHINE_RPC_REQUEST_QUEUE`` via ``BLPOP`` AND listening on
  ``MACHINE_REVOCATIONS_CHANNEL`` to evict pooled OpenSOL ``AsyncBackend`` handles.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import mimetypes
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar, cast

from sqlmodel import col, select

from kaly.gateway.errors import GatewayHTTPError
from kaly.gateway.machine_dispatch import (
    MACHINE_RPC_REQUEST_QUEUE,
    MachineRpcError,
    MachineRpcRequest,
    MachineRpcResponse,
    machine_rpc_reply_key,
)
from kaly.machine.backend import (
    ControlEndpoint,
    FilesVia,
    MachineBackend,
    MachineBackendProfile,
    MachineBusyError,
    MachineCapabilities,
    MachineConfigError,
    MachineCreateSpec,
    MachineDaemonError,
    MachineHandle,
    MachineLostError,
    MachineOwnershipMode,
    MachineUnavailableError,
    MachineUnsupportedError,
    RequestedForkFidelity,
    SnapshotError,
)
from kaly.machine.daemon_client import MachineDaemonClient
from kaly.machine.keepalive import KeepAwakeManager, KeepAwakeState
from kaly.machine.opensol_runtime import (
    OpenSolBackendView,
    sanitize_content_disposition_filename,
)
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.snapshots import PortableSnapshotBackend
from kaly.spi.plumbing import delete_artifact_blob
from kaly.spi.protocols import ArtifactStore
from kaly.storage.db import Database
from kaly.storage.ids import new_id
from kaly.storage.models import Machine
from kaly.storage.redis import MACHINE_REVOCATIONS_CHANNEL, RedisClient

logger = logging.getLogger(__name__)

_DEFAULT_MAX_BINARY_BYTES = 16 * 1024 * 1024  # 16 MiB
_DEFAULT_REPLY_TTL_SECONDS = 60
_T = TypeVar("_T")


def _map_domain_error(exc: Exception) -> GatewayHTTPError:
    """Translate Machine/Transport/OS domain exceptions into ``GatewayHTTPError``."""
    if isinstance(exc, GatewayHTTPError):
        return exc
    if isinstance(exc, MachineLostError):
        return GatewayHTTPError(410, "machine_lost", exc.message, details=exc.details)
    if isinstance(exc, MachineBusyError):
        return GatewayHTTPError(409, "machine_busy", exc.message, details=exc.details)
    if isinstance(exc, MachineUnsupportedError):
        return GatewayHTTPError(400, "unsupported", exc.message, details=exc.details)
    if isinstance(exc, MachineUnavailableError):
        return GatewayHTTPError(503, exc.code, exc.message, details=exc.details)
    if isinstance(exc, MachineConfigError):
        return GatewayHTTPError(400, "machine_config_error", exc.message, details=exc.details)
    if isinstance(exc, SnapshotError):
        status = 404 if exc.code == "snapshot_not_found" else 500
        return GatewayHTTPError(status, exc.code, exc.message, details=exc.details)
    if isinstance(exc, MachineDaemonError):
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


def _coerce_ownership(raw: Any) -> MachineOwnershipMode:
    return "attached" if str(raw or "managed") == "attached" else "managed"


def _coerce_optional_ownership(raw: Any) -> MachineOwnershipMode | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return "attached" if text == "attached" else "managed"


def _opt_str(payload: Mapping[str, Any], key: str) -> str | None:
    raw = payload.get(key)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _parse_optional_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _extract_str_list(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set)):
        return [v for v in raw if isinstance(v, str) and v]
    return None


async def apply_machine_revocation_event(
    *,
    registry: MachineBackendRegistry | None,
    keep_awake_manager: KeepAwakeManager | None,
    payload: Mapping[str, Any],
) -> int:
    """Apply one ``MACHINE_REVOCATIONS_CHANNEL`` event to local Worker caches & leases.

    Handles both ``keep_awake_cancel`` (with optional race-free ``replace_before``
    timestamp) and scoped credential/tombstone revocations.
    """
    ev_type = str(payload.get("type") or "")
    if ev_type == "keep_awake_cancel":
        if keep_awake_manager is None:
            return 0
        replace_before = _parse_optional_iso_datetime(payload.get("replace_before"))
        targets: list[str] = []
        single_mid = payload.get("machine_id")
        if isinstance(single_mid, str) and single_mid:
            targets.append(single_mid)
        multi_mids = _extract_str_list(payload.get("machine_ids"))
        if multi_mids:
            for mid in multi_mids:
                if mid not in targets:
                    targets.append(mid)
        for mid in targets:
            await keep_awake_manager.cancel(mid, if_created_before=replace_before)
        return 0

    machine_ids = _extract_str_list(payload.get("machine_ids"))
    if keep_awake_manager is not None and machine_ids:
        for mid in machine_ids:
            await keep_awake_manager.cancel(mid)

    if registry is None:
        return 0

    profile_id = payload.get("profile_id")
    profile_id_str = profile_id if isinstance(profile_id, str) and profile_id else None
    cred_fp = payload.get("credential_fingerprint")
    cred_fp_str = cred_fp if isinstance(cred_fp, str) and cred_fp else None
    rg_ids = _extract_str_list(payload.get("resource_group_ids"))
    namespace = payload.get("namespace")
    namespace_str = namespace if isinstance(namespace, str) and namespace else None
    if namespace_str is None and payload.get("scope_type") == "namespace":
        scope_id = payload.get("scope_id")
        if isinstance(scope_id, str) and scope_id:
            namespace_str = scope_id
    preserve_gc = bool(
        payload.get("preserve_gc_profiles")
        or ev_type == "tombstone"
        or payload.get("scope_type") in ("namespace", "resource_group")
    )

    evicted = registry.evict_credentials(
        profile_id=profile_id_str,
        credential_fingerprint=cred_fp_str,
        resource_group_ids=rg_ids,
        machine_ids=machine_ids,
        namespace=namespace_str,
        preserve_gc_profiles=preserve_gc,
    )
    logger.info(
        "Evicted %d pooled OpenSOL AsyncBackend entries on %s",
        evicted,
        ev_type or "revocation",
    )
    return evicted


# ---------------------------------------------------------------------------
# LocalMachineCommandDispatcher
# ---------------------------------------------------------------------------


class LocalMachineCommandDispatcher:
    """Worker-side ``MachineCommandDispatcher`` backed by ``MachineBackendRegistry``."""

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

    async def _lookup_machine_scope(
        self, machine_id: str, *, allow_missing: bool = False
    ) -> tuple[str, str]:
        if self._database is None:
            return "default", "default"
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
        if allow_missing:
            return "default", "default"
        raise MachineUnavailableError(
            f"Machine '{machine_id}' scope could not be resolved from database",
            details={"machine_id": machine_id},
        )

    async def _resolve_backend_and_handle(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
        allow_missing_scope: bool = False,
    ) -> tuple[MachineBackend, MachineHandle]:
        namespace, rg_id = await self._lookup_machine_scope(
            machine_id, allow_missing=allow_missing_scope
        )
        backend = self._registry.get(backend_type)
        handle = MachineHandle.from_machine_ref(
            machine_ref,
            machine_id=machine_id,
            backend_type=backend_type,
            namespace=namespace,
            resource_group_id=rg_id,
            ownership_mode=_coerce_optional_ownership(ownership_mode),
        )
        return backend, handle

    async def _try_daemon_endpoint(
        self, backend: MachineBackend, handle: MachineHandle
    ) -> ControlEndpoint | None:
        """Attempt to resolve Tier-2 daemon endpoint; returns ``None`` if daemon is disabled."""
        try:
            return await backend.get_control_endpoint(handle)
        except MachineConfigError as exc:
            # daemon_dial.mode == "none" -> fall through to OpenSOL O4 transfer if supported.
            if exc.details.get("dial_mode") == "none":
                return None
            raise

    @staticmethod
    def _intersect_persisted_files_caps(
        caps: MachineCapabilities,
        handle: MachineHandle,
    ) -> MachineCapabilities:
        """Intersect persisted ``handle.capabilities.files`` so restarts keep ro/disabled."""
        persisted = handle.capabilities
        if persisted is None:
            return caps
        if not persisted.files.enabled and caps.files.enabled:
            from dataclasses import replace

            from kaly.machine.backend import FilesCapabilitiesProjection

            return replace(
                caps,
                files=FilesCapabilitiesProjection(
                    enabled=False,
                    mode=persisted.files.mode,
                    supports_list=False,
                    via="none",
                ),
            )
        if persisted.files.mode == "ro" and caps.files.mode != "ro":
            from dataclasses import replace

            return replace(
                caps,
                files=replace(caps.files, mode="ro"),
            )
        return caps

    async def _resolve_files_channel(
        self, backend: MachineBackend, handle: MachineHandle
    ) -> tuple[FilesVia, ControlEndpoint | None, MachineCapabilities]:
        """Route file operations strictly via ``capabilities.files.via``."""
        if isinstance(backend, OpenSolBackendView):
            caps = self._intersect_persisted_files_caps(
                backend.capabilities(
                    ownership_mode=handle.ownership_mode,
                    profile_id=handle.profile_id,
                    machine_id=handle.machine_id,
                ),
                handle,
            )
            if not caps.files.enabled:
                return "none", None, caps
            if caps.daemon.enabled:
                endpoint = await self._try_daemon_endpoint(backend, handle)
                # Re-project after daemon handshake populates live /v1/capabilities.
                caps = self._intersect_persisted_files_caps(
                    backend.capabilities(
                        ownership_mode=handle.ownership_mode,
                        profile_id=handle.profile_id,
                        machine_id=handle.machine_id,
                    ),
                    handle,
                )
                if not caps.files.enabled:
                    return "none", None, caps
                if caps.files.via == "machine_daemon" and endpoint is not None:
                    return "machine_daemon", endpoint, caps
                return caps.files.via, None, caps
            return caps.files.via, None, caps

        # Custom non-OpenSOL MachineBackend: respect explicit files.via when daemon disabled files.
        endpoint = await self._try_daemon_endpoint(backend, handle)
        caps = self._intersect_persisted_files_caps(
            backend.capabilities(ownership_mode=handle.ownership_mode),
            handle,
        )
        if not caps.files.enabled:
            return "none", None, caps
        if endpoint is not None:
            return "machine_daemon", endpoint, caps
        return caps.files.via, None, caps

    def _prune_stale_lease_keys(self) -> None:
        for ref_key in [
            ref
            for ref, mid in self._lease_key_by_ref.items()
            if self._keep_awake_manager.get_state(mid) is None
        ]:
            self._lease_key_by_ref.pop(ref_key, None)

    async def _cancel_lease_for_machine(self, machine_id: str, machine_ref: str) -> None:
        await self._keep_awake_manager.cancel(machine_id)
        prior_key = self._lease_key_by_ref.pop(machine_ref, None)
        if prior_key and prior_key != machine_id:
            await self._keep_awake_manager.cancel(prior_key)
        self._prune_stale_lease_keys()

    async def _update_keep_awake_lease(
        self,
        *,
        backend: MachineBackend,
        handle: MachineHandle,
        machine_id: str,
        machine_ref: str,
        requested_ttl_seconds: int,
    ) -> KeepAwakeState:
        self._prune_stale_lease_keys()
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

    async def list_backends(self) -> dict[str, Any]:
        return {"backends": self._registry.list_backends()}

    async def create_machine(
        self,
        *,
        resource_group_id: str,
        namespace: str,
        backend_type: str,
        ownership_mode: str = "managed",
        source: Mapping[str, Any] | None = None,
        resolved_source: Mapping[str, Any] | None = None,
        access_mode: str = "concurrent",
        keep_awake_seconds: int | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        del access_mode

        async def _impl() -> dict[str, Any]:
            eff_ownership = _coerce_ownership(ownership_mode)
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
            explicit_profile: MachineBackendProfile | None = None
            raw_profile = opts.get("machine_profile")
            if isinstance(raw_profile, MachineBackendProfile):
                explicit_profile = raw_profile
            elif isinstance(raw_profile, Mapping):
                profile_payload = dict(raw_profile)
                profile_payload.setdefault("backend", backend_type)
                profile_payload.setdefault("ownership_mode", eff_ownership)
                explicit_profile = MachineBackendProfile.from_dict(profile_payload)

            resolved_snap_ref: str | None = None
            resolved_snap_fid: Any = None
            resolved_snap_backend: str | None = None
            base_snap_id: str | None = None
            if isinstance(resolved_source, Mapping) and resolved_source.get("kind") == "snapshot":
                base_snap_id = str(resolved_source.get("snapshot_id") or "") or None
                resolved_snap_ref = str(resolved_source.get("snapshot_ref") or "") or None
                resolved_snap_fid = resolved_source.get("actual_fidelity")
                resolved_snap_backend = str(resolved_source.get("backend_type") or "") or None

            handle = await backend.create(
                MachineCreateSpec(
                    machine_id=machine_id,
                    namespace=namespace,
                    resource_group_id=resource_group_id,
                    backend_type=backend_type,
                    ownership_mode=eff_ownership,
                    profile=explicit_profile,
                    sandbox_spec=sandbox_spec,
                    source=cast(Any, source),
                    resolved_snapshot_ref=resolved_snap_ref,
                    resolved_snapshot_fidelity=resolved_snap_fid,
                    resolved_snapshot_backend=resolved_snap_backend,
                    labels=labels,
                )
            )

            # Fallback snapshot restore for custom backends exposing local_layout.
            if (
                resolved_snap_ref is not None
                and not isinstance(backend, OpenSolBackendView)
                and self._snapshot_backend is not None
                and handle.local_layout
                and "workspace_dir" in handle.local_layout
            ):
                try:
                    await self._snapshot_backend.restore_snapshot(
                        snapshot_ref=resolved_snap_ref,
                        namespace=namespace,
                        dest_dir=handle.local_layout["workspace_dir"],
                    )
                except BaseException:
                    with contextlib.suppress(Exception):
                        await backend.destroy(handle)
                    raise

            machine_ref = handle.to_machine_ref()
            awake_until_iso: str | None = None
            if (
                eff_ownership == "managed"
                and keep_awake_seconds is not None
                and keep_awake_seconds > 0
            ):
                ka_state = await self._update_keep_awake_lease(
                    backend=backend,
                    handle=handle,
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    requested_ttl_seconds=keep_awake_seconds,
                )
                if ka_state.awake_until is not None:
                    awake_until_iso = ka_state.awake_until.isoformat()

            caps = (
                handle.capabilities
                if handle.capabilities is not None
                else (
                    backend.capabilities(
                        profile=explicit_profile,
                        ownership_mode=eff_ownership,
                    )
                    if isinstance(backend, OpenSolBackendView)
                    else backend.capabilities(ownership_mode=eff_ownership)
                )
            )
            return {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "ownership_mode": eff_ownership,
                "base_snapshot_id": base_snap_id,
                "awake_until": awake_until_iso,
                "capabilities": caps.to_dict(),
            }

        return await self._run_mapped(_impl())

    async def fork_machine(
        self,
        *,
        source_machine_id: str,
        source_machine_ref: str,
        source_backend_type: str,
        source_ownership_mode: str | None = None,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: str = "auto",
        keep_awake_seconds: int | None = None,
        target_machine_id: str | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, source_handle = await self._resolve_backend_and_handle(
                machine_id=source_machine_id,
                machine_ref=source_machine_ref,
                backend_type=source_backend_type,
                ownership_mode=source_ownership_mode,
            )
            if source_handle.ownership_mode == "attached":
                raise MachineUnsupportedError(
                    f"Attached machine '{source_machine_id}' cannot be forked"
                )
            fork_fn = getattr(backend, "fork_machine", None)
            if not callable(fork_fn):
                raise MachineUnsupportedError(
                    f"Backend '{source_backend_type}' does not support fork_machine"
                )
            child_id = target_machine_id or new_id("m")
            fork_res = await fork_fn(
                source_handle,
                target_machine_id=child_id,
                target_resource_group_id=target_resource_group_id,
                target_namespace=target_namespace,
                fidelity=cast(RequestedForkFidelity, fidelity),
            )
            child_handle = fork_res.handle
            machine_ref = child_handle.to_machine_ref()
            awake_until_iso: str | None = None
            if (
                child_handle.ownership_mode == "managed"
                and keep_awake_seconds is not None
                and keep_awake_seconds > 0
            ):
                ka_state = await self._update_keep_awake_lease(
                    backend=backend,
                    handle=child_handle,
                    machine_id=child_handle.machine_id,
                    machine_ref=machine_ref,
                    requested_ttl_seconds=keep_awake_seconds,
                )
                if ka_state.awake_until is not None:
                    awake_until_iso = ka_state.awake_until.isoformat()
            return {
                "machine_id": child_handle.machine_id,
                "machine_ref": machine_ref,
                "ownership_mode": child_handle.ownership_mode,
                "parent_machine_id": source_machine_id,
                "actual_fidelity": fork_res.actual_fidelity,
                "awake_until": awake_until_iso,
                "capabilities": fork_res.capabilities.to_dict(),
            }

        return await self._run_mapped(_impl())

    async def exec_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        cmd: str | list[str],
        ownership_mode: str | None = None,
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
                ownership_mode=ownership_mode,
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
            if keep_awake_seconds is not None and handle.ownership_mode == "managed":
                ka_state = await self._update_keep_awake_lease(
                    backend=backend,
                    handle=handle,
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    requested_ttl_seconds=keep_awake_seconds,
                )
                out["keep_awake_supported"] = ka_state.supported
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
        ownership_mode: str | None = None,
        path: str = ".",
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            via, endpoint, _caps = await self._resolve_files_channel(backend, handle)
            if via == "machine_daemon" and endpoint is not None:
                async with MachineDaemonClient(endpoint) as td:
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
            raise MachineUnsupportedError(
                f"Directory listing is unsupported on machine '{machine_id}' "
                f"(capabilities.files.via='{via}', supports_list=false)",
                details={"machine_id": machine_id, "supports_list": False, "via": via},
            )

        return await self._run_mapped(_impl())

    async def read_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        ownership_mode: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            via, endpoint, _caps = await self._resolve_files_channel(backend, handle)
            if via == "machine_daemon" and endpoint is not None:
                async with MachineDaemonClient(endpoint) as td:
                    res = await td.read_file_with_meta(path, offset=offset or 0, limit=limit)
                return {
                    "path": path,
                    "content": res.content.decode("utf-8", errors="replace"),
                    "size": res.total_size if res.total_size is not None else len(res.content),
                    "truncated": res.truncated,
                }
            if via == "opensol_transfer" and isinstance(backend, OpenSolBackendView):
                return await backend.transfer_read_file(
                    handle, path, offset=offset, limit=limit
                )
            raise MachineUnsupportedError(
                f"File read is unsupported on machine '{machine_id}' "
                f"(capabilities.files.via='{via}')"
            )

        return await self._run_mapped(_impl())

    async def write_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        content: str,
        ownership_mode: str | None = None,
        create_dirs: bool = True,
    ) -> dict[str, Any]:
        raw_bytes = content.encode("utf-8")

        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            via, endpoint, caps = await self._resolve_files_channel(backend, handle)
            if via == "machine_daemon" and endpoint is not None:
                if caps.files.mode == "ro":
                    raise PermissionError(
                        f"Machine '{machine_id}' files are configured read-only (mode='ro')"
                    )
                async with MachineDaemonClient(endpoint) as td:
                    res = await td.write_file(path, raw_bytes, mkdir=create_dirs)
                return {"path": res.path, "bytes_written": res.bytes_written}
            if via == "opensol_transfer" and isinstance(backend, OpenSolBackendView):
                return await backend.transfer_write_file(handle, path, raw_bytes)
            raise MachineUnsupportedError(
                f"File write is unsupported on machine '{machine_id}' "
                f"(capabilities.files.via='{via}')"
            )

        return await self._run_mapped(_impl())

    async def upload_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        content: bytes,
        ownership_mode: str | None = None,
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

        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            via, endpoint, caps = await self._resolve_files_channel(backend, handle)
            if via == "machine_daemon" and endpoint is not None:
                if caps.files.mode == "ro":
                    raise PermissionError(
                        f"Machine '{machine_id}' files are configured read-only (mode='ro')"
                    )
                async with MachineDaemonClient(endpoint) as td:
                    res = await td.upload_file(path, content, mkdir=True, multipart=True)
                return {"path": res.path, "bytes_written": res.bytes_written}
            if via == "opensol_transfer" and isinstance(backend, OpenSolBackendView):
                return await backend.transfer_write_file(handle, path, content)
            raise MachineUnsupportedError(
                f"File upload is unsupported on machine '{machine_id}' "
                f"(capabilities.files.via='{via}')"
            )

        return await self._run_mapped(_impl())

    async def download_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            via, endpoint, _caps = await self._resolve_files_channel(backend, handle)
            if via == "machine_daemon" and endpoint is not None:
                chunks: list[bytes] = []
                total = 0
                async with MachineDaemonClient(endpoint) as td:
                    async for chunk in td.download_file(path):
                        total += len(chunk)
                        if total > self._max_binary_bytes:
                            raise GatewayHTTPError(
                                413,
                                "payload_too_large",
                                (
                                    "Download exceeds max_binary_bytes "
                                    f"({self._max_binary_bytes} bytes)"
                                ),
                                details={"size": total, "max_binary_bytes": self._max_binary_bytes},
                            )
                        chunks.append(chunk)
                filename = sanitize_content_disposition_filename(
                    Path(path).name or "download.bin"
                )
                guessed, _ = mimetypes.guess_type(filename)
                return {
                    "content": b"".join(chunks),
                    "content_type": guessed or "application/octet-stream",
                    "content_disposition": f'attachment; filename="{filename}"',
                }
            if via == "opensol_transfer" and isinstance(backend, OpenSolBackendView):
                return await backend.transfer_download_file(
                    handle, path, max_binary_bytes=self._max_binary_bytes
                )
            raise MachineUnsupportedError(
                f"File download is unsupported on machine '{machine_id}' "
                f"(capabilities.files.via='{via}')"
            )

        return await self._run_mapped(_impl())

    async def keep_awake(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        duration_seconds: int,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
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
        ownership_mode: str | None = None,
        fidelity: str = "auto",
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            if handle.ownership_mode == "attached":
                raise MachineUnsupportedError(
                    f"Attached machine '{machine_id}' does not support snapshots"
                )
            snap_fn = getattr(backend, "create_snapshot", None)
            if callable(snap_fn):
                res = await snap_fn(
                    handle,
                    fidelity=cast(RequestedForkFidelity, fidelity),
                    label=label,
                    metadata=metadata,
                )
                return {
                    "snapshot_ref": res.snapshot_ref,
                    "actual_fidelity": res.actual_fidelity,
                    "machine_id": machine_id,
                    "size_bytes": res.size_bytes,
                    "sha256": res.sha256,
                    "metadata": dict(res.metadata),
                }
            # Fallback for custom MachineBackend exposing local_layout + PortableSnapshotBackend
            if fidelity == "memory_and_fs":
                raise MachineUnsupportedError(
                    f"snapshot(memory_and_fs) is unsupported on '{backend_type}'"
                )
            if self._snapshot_backend is None or not (
                handle.local_layout and "workspace_dir" in handle.local_layout
            ):
                raise MachineUnsupportedError(
                    f"Snapshots are unsupported on backend '{backend_type}'"
                )
            labels: dict[str, str] = {}
            if label:
                labels["label"] = label
            if isinstance(metadata, Mapping):
                for k, v in metadata.items():
                    labels[k] = str(v)
            meta = await self._snapshot_backend.create_snapshot(
                source_dir=handle.local_layout["workspace_dir"],
                namespace=handle.namespace,
                resource_group_id=handle.resource_group_id,
                machine_id=machine_id,
                labels=labels,
            )
            return {
                "snapshot_ref": meta.snapshot_ref,
                "actual_fidelity": "filesystem_only",
                "machine_id": machine_id,
                "size_bytes": meta.size_bytes,
                "sha256": meta.sha256,
                "metadata": {
                    "file_count": meta.file_count,
                    "excluded_count": meta.excluded_count,
                    "labels": dict(meta.labels),
                },
            }

        return await self._run_mapped(_impl())

    async def delete_snapshot(
        self,
        *,
        snapshot_id: str,
        snapshot_ref: str | None = None,
        backend_type: str | None = None,
        namespace: str | None = None,
        resource_group_id: str | None = None,
    ) -> dict[str, Any]:
        del backend_type
        target_ref = snapshot_ref or snapshot_id
        if self._artifact_store is None:
            return {
                "snapshot_id": snapshot_id,
                "deleted": False,
                "supported": False,
            }
        if not target_ref.startswith("artifact://") and not snapshot_ref:
            artifact_ref = f"artifact://{target_ref}"
        elif target_ref.startswith("artifact://"):
            artifact_ref = target_ref
        else:
            # Non-artifact native snapshot ref without native deletion support: fail closed.
            return {
                "snapshot_id": snapshot_id,
                "deleted": False,
                "supported": False,
            }
        eff_ns = (namespace or "").strip()
        if not eff_ns:
            raise GatewayHTTPError(
                400,
                "invalid_request",
                "delete_snapshot requires 'namespace' for scoped blob deletion",
            )
        deleted = await self._run_mapped(
            delete_artifact_blob(
                self._artifact_store,
                namespace=eff_ns,
                artifact_uri=artifact_ref,
                resource_group_id=resource_group_id,
            )
        )
        if deleted is None:
            return {
                "snapshot_id": snapshot_id,
                "deleted": False,
                "supported": False,
            }
        return {
            "snapshot_id": snapshot_id,
            "deleted": deleted,
            "supported": True,
            "already_missing": not deleted,
        }

    async def retire_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            await self._cancel_lease_for_machine(machine_id, machine_ref)
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
                allow_missing_scope=True,
            )
            if handle.ownership_mode == "attached":
                detach_fn = getattr(backend, "detach", None)
                if callable(detach_fn):
                    await detach_fn(handle)
                return {"machine_id": machine_id, "detached": True, "destroyed": False}
            await backend.destroy(handle)
            return {"machine_id": machine_id, "destroyed": True}

        return await self._run_mapped(_impl())

    async def detach_machine(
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
                ownership_mode="attached",
                allow_missing_scope=True,
            )
            detach_fn = getattr(backend, "detach", None)
            if callable(detach_fn):
                await detach_fn(handle)
            return {"machine_id": machine_id, "detached": True}

        return await self._run_mapped(_impl())

    async def process_operation(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        action: str,
        ownership_mode: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            backend, handle = await self._resolve_backend_and_handle(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
                ownership_mode=ownership_mode,
            )
            if not isinstance(backend, OpenSolBackendView):
                raise MachineUnsupportedError(
                    f"Layer-3 process operations are unsupported on '{backend_type}'"
                )
            return await backend.process_operation(
                handle,
                action=cast(Any, action),
                params=params,
            )

        return await self._run_mapped(_impl())


# ---------------------------------------------------------------------------
# MachineRpcWorker (Redis BLPOP Consumer + Revocation Pool Eviction Listener)
# ---------------------------------------------------------------------------


class MachineRpcWorker:
    """Portless Redis ``BLPOP`` consumer serving Gateway Direct Machine RPC requests."""

    def __init__(
        self,
        *,
        redis: RedisClient,
        dispatcher: LocalMachineCommandDispatcher,
        registry: MachineBackendRegistry | None = None,
        keep_awake_manager: KeepAwakeManager | None = None,
        request_queue: str = MACHINE_RPC_REQUEST_QUEUE,
        max_concurrency: int = 8,
        reply_ttl_seconds: int = _DEFAULT_REPLY_TTL_SECONDS,
        blpop_timeout_seconds: float = 1.0,
        enable_revocation_listener: bool = True,
    ) -> None:
        self._redis = redis
        self._dispatcher = dispatcher
        self._registry = registry
        self._keep_awake_manager = keep_awake_manager
        self._request_queue = request_queue
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._reply_ttl_seconds = max(1, reply_ttl_seconds)
        self._blpop_timeout = max(0.05, blpop_timeout_seconds)
        self._enable_revocation_listener = enable_revocation_listener
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._revocation_task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[None]] = set()
        self._handlers: dict[str, Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]] = {
            "create_machine": self._rpc_create_machine,
            "fork_machine": self._rpc_fork_machine,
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
            "detach_machine": self._rpc_detach_machine,
            "process_operation": self._rpc_process_operation,
            "list_backends": self._rpc_list_backends,
        }

    def start(self) -> None:
        """Start the background ``BLPOP`` consumer and optional revocation eviction listener."""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._run_loop(), name="kaly-machine-rpc")
        if self._enable_revocation_listener and (
            self._registry is not None or self._keep_awake_manager is not None
        ):
            self._revocation_task = asyncio.create_task(
                self._run_revocation_listener(), name="kaly-machine-revocations"
            )

    async def stop(self) -> None:
        """Stop consuming new RPC requests and wait for in-flight dispatches to complete."""
        self._stop_event.set()
        for task in (self._loop_task, self._revocation_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._loop_task = None
        self._revocation_task = None
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
            self._inflight.clear()

    async def _run_revocation_listener(self) -> None:
        while not self._stop_event.is_set():
            try:
                async for _, payload in self._redis.subscribe_json(MACHINE_REVOCATIONS_CHANNEL):
                    await apply_machine_revocation_event(
                        registry=self._registry,
                        keep_awake_manager=self._keep_awake_manager,
                        payload=payload,
                    )
                    if self._stop_event.is_set():
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "Revocation listener reconnecting after transient error", exc_info=True
                )
                await asyncio.sleep(1.0)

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
                name="kaly-machine-rpc-call",
            )
            self._inflight.add(task)
            task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._inflight.discard(task)
        self._semaphore.release()

    async def handle_request(self, req: MachineRpcRequest) -> MachineRpcResponse:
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
            ownership_mode=str(p.get("ownership_mode") or "managed"),
            source=p.get("source"),
            resolved_source=p.get("resolved_source"),
            access_mode=str(p.get("access_mode") or "concurrent"),
            keep_awake_seconds=p.get("keep_awake_seconds"),
            options=p.get("options"),
        )

    async def _rpc_fork_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.fork_machine(
            source_machine_id=_req_str(p, "source_machine_id"),
            source_machine_ref=_req_str(p, "source_machine_ref"),
            source_backend_type=_req_str(p, "source_backend_type"),
            source_ownership_mode=_opt_str(p, "source_ownership_mode"),
            target_resource_group_id=_req_str(p, "target_resource_group_id"),
            target_namespace=_req_str(p, "target_namespace"),
            fidelity=str(p.get("fidelity") or "auto"),
            keep_awake_seconds=p.get("keep_awake_seconds"),
            target_machine_id=p.get("target_machine_id"),
        )

    async def _rpc_exec_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        if "cmd" not in p or p["cmd"] is None:
            raise GatewayHTTPError(400, "invalid_request", "Missing required field 'cmd'")
        return await self._dispatcher.exec_machine(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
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
            ownership_mode=_opt_str(p, "ownership_mode"),
            path=str(p.get("path") or "."),
        )

    async def _rpc_read_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.read_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
            path=_req_str(p, "path"),
            offset=p.get("offset"),
            limit=p.get("limit"),
        )

    async def _rpc_write_file(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.write_file(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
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
            ownership_mode=_opt_str(p, "ownership_mode"),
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
            ownership_mode=_opt_str(p, "ownership_mode"),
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
            ownership_mode=_opt_str(p, "ownership_mode"),
            duration_seconds=_req_int(p, "duration_seconds"),
        )

    async def _rpc_create_snapshot(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.create_snapshot(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
            fidelity=str(p.get("fidelity") or "auto"),
            label=p.get("label"),
            metadata=p.get("metadata"),
        )

    async def _rpc_delete_snapshot(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.delete_snapshot(
            snapshot_id=_req_str(p, "snapshot_id"),
            snapshot_ref=p.get("snapshot_ref"),
            backend_type=p.get("backend_type"),
            namespace=p.get("namespace"),
            resource_group_id=p.get("resource_group_id"),
        )

    async def _rpc_retire_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.retire_machine(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
        )

    async def _rpc_detach_machine(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.detach_machine(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
        )

    async def _rpc_process_operation(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.process_operation(
            machine_id=_req_str(p, "machine_id"),
            machine_ref=_req_str(p, "machine_ref"),
            backend_type=_req_str(p, "backend_type"),
            ownership_mode=_opt_str(p, "ownership_mode"),
            action=_req_str(p, "action"),
            params=p.get("params"),
        )

    async def _rpc_list_backends(self, _p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._dispatcher.list_backends()


__all__ = [
    "LocalMachineCommandDispatcher",
    "MachineRpcWorker",
    "apply_machine_revocation_event",
]
