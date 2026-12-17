"""Single generic OpenSOL Machine runtime (zero vendor hardcoding, zero legacy fallbacks).

Implements Design 04, Design 07, and Overlay ``machine-opensol-unification.md``:
- Drives ALL OpenSOL backends through ``opensol.BackendConfig.from_dict()``,
  ``opensol.SandboxSpec.from_dict()``, ``config.inspect_capabilities()`` (O3),
  and ``opensol.list_backends()`` (O3) with zero ``if backend == "<vendor>"``
  branches and zero hand-written Docker CLI / local subprocess fallbacks.
- Pools ``opensol.AsyncBackend`` handles keyed by
  ``(profile_id, credential_fingerprint)`` with explicit eviction on credential
  rotation or ``POST /v3/revocations``.
- Provides ``acquire()`` / ``MachineLease`` / ``release()`` with transparent
  wake of stopped ``managed`` sandboxes, O1 ``set_timeout`` in-memory keepalive,
  and strict no-stop-on-release semantics.
- Enforces honest ``managed`` vs. ``attached`` error mapping
  (``MachineLostError`` vs. ``MachineUnavailableError``).
- Dials Tier-2 in-guest Go daemons via ``DaemonDialConfig``
  (``none | local_uds | direct_http | opensol_expose | ssh_forward``; zero
  Linux Landlock flags) using O2 ``sandbox.expose_port()`` for
  ``opensol_expose`` and querying ``GET /v1/capabilities`` for real guest caps.
- Implements unified live ``Fork`` and pure logical ``Snapshot`` derivation with
  honest ``ForkFidelity``, ``GET /v1/state`` -> ``409 machine_busy`` guard,
  post-fork ``POST /v1/reset-ephemeral``, and O4 ``export_archive`` /
  ``import_archive`` + ``PortableSnapshotBackend`` fallback.
- Implements layered file transfer (Tier-2 daemon ``/v1/files/*`` vs. O4
  ``Connection.transfer`` via ``transfer_read_file`` / ``transfer_write_file`` /
  ``transfer_download_file`` and archive ``export_archive`` / ``import_archive``)
  plus optional Layer-3 ``ProcessManager`` operations.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import importlib
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import anyio
import httpx

from kaly.spi.plumbing import ManagedAsyncClient, read_artifact_blob, write_artifact_blob
from kaly.spi.protocols import ArtifactStore

from ._opensol_daemon import (
    ManagedDaemon,
    ManagedSshForward,
    create_local_layout_sync,
    endpoint_dial_fingerprint,
    ensure_local_daemon,
    ensure_ssh_forward,
    format_endpoint_template,
    remove_local_dirs_sync,
    sanitize_content_disposition_filename,
    terminate_process_group,
)
from ._opensol_ops import (
    DEFAULT_MAX_ARCHIVE_BYTES,
    collect_async_stream,
    extra_exclude_prefixes,
    iter_bytes_chunks,
    match_error_class,
    normalize_command,
    resolve_workspace_root,
    run_process_operation,
    run_transfer_download_file,
    run_transfer_read_file,
    run_transfer_write_file,
)
from .backend import (
    CAPABILITY_OVERRIDE_UNSET,
    ControlEndpoint,
    DaemonDialConfig,
    DaemonDialMode,
    ExecResult,
    ForkFidelity,
    ForkResult,
    LogicalSnapshotResult,
    MachineBackendProfile,
    MachineBusyError,
    MachineCapabilities,
    MachineConfigError,
    MachineCreateSpec,
    MachineError,
    MachineHandle,
    MachineInspectResult,
    MachineLease,
    MachineLostError,
    MachineOwnershipMode,
    MachineUnavailableError,
    MachineUnsupportedError,
    RequestedForkFidelity,
    project_machine_capabilities,
)
from .daemon_client import DaemonCapabilities, MachineDaemonClient
from .snapshots import (
    PortableSnapshotBackend,
    copy_directory_sanitized_sync,
    decompress_and_validate_tar_zst,
    filter_and_compress_tar_bytes,
    sanitize_tar_bytes,
)

logger = logging.getLogger(__name__)

_TERMINAL_LOST_STATES: frozenset[str] = frozenset({"failed", "completed"})
_SAFE_LOCAL_ENV_VARS: tuple[str, ...] = ("PATH", "LANG", "TERM")
StopIdleStatus = Literal["stopped", "already_stopped", "busy", "pending", "unsupported"]


# ---------------------------------------------------------------------------
# Pure Helpers
# ---------------------------------------------------------------------------


def _credential_fingerprint(profile: MachineBackendProfile) -> str:
    """Compute a deterministic hash over all credential/config inputs of a profile."""
    material = {
        "backend": profile.backend,
        "opensol_config": dict(profile.opensol_config),
        "opensol_connection_config": (
            dict(profile.opensol_connection_config)
            if profile.opensol_connection_config is not None
            else None
        ),
        "opensol_process_manager_config": (
            dict(profile.opensol_process_manager_config)
            if profile.opensol_process_manager_config is not None
            else None
        ),
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalize_profile_value(value: Any) -> Any:
    """Recursively convert dataclass/mapping/sequence/set values into canonical JSON forms."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _normalize_profile_value(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _normalize_profile_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_profile_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized_items = [_normalize_profile_value(item) for item in value]
        normalized_items.sort(
            key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
        )
        return normalized_items
    return value


def _boot_profile_fingerprint(profile: MachineBackendProfile) -> str:
    """Compute a full deterministic fingerprint over every field of ``MachineBackendProfile``."""
    material = _normalize_profile_value(profile)
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _merge_sandbox_spec(
    profile: MachineBackendProfile,
    spec: MachineCreateSpec,
) -> dict[str, Any]:
    """Merge ``profile.default_sandbox_spec`` + ``spec.sandbox_spec`` with audit labels."""
    merged: dict[str, Any] = dict(profile.default_sandbox_spec)
    merged.update(spec.sandbox_spec)

    merged_labels: dict[str, str] = {}
    for src in (
        profile.default_sandbox_spec.get("labels"),
        spec.sandbox_spec.get("labels"),
        spec.labels,
    ):
        if isinstance(src, Mapping):
            for k, v in src.items():
                merged_labels[str(k)] = str(v)
    merged_labels["kaly.namespace"] = spec.namespace
    merged_labels["kaly.rg_id"] = spec.resource_group_id
    merged_labels["kaly.machine_id"] = spec.machine_id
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


def _parse_rfc3339_remaining_seconds(raw: str | None) -> float | None:
    """Parse an RFC3339/ISO8601 timestamp and return remaining seconds from now."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt - datetime.now(UTC)).total_seconds()


@dataclass
class _PooledBackendEntry:
    profile_id: str
    credential_fingerprint: str
    backend_name: str
    config: Any
    backend: Any
    full_capabilities: dict[str, Any]
    connection_backend: Any | None = None
    connection_caps: Any = CAPABILITY_OVERRIDE_UNSET
    pm_config: Any | None = None
    pm_caps: Any = CAPABILITY_OVERRIDE_UNSET


def _extract_fork_and_transfer_caps(
    entry: _PooledBackendEntry,
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """Extract OpenSOL ``sandbox.fork`` and ``connection.transfer`` capability maps."""
    sm = entry.full_capabilities.get("sandbox_manager")
    sb_caps = sm.get("sandbox") if isinstance(sm, Mapping) else None
    fork_caps = (
        sb_caps.get("fork")
        if isinstance(sb_caps, Mapping) and isinstance(sb_caps.get("fork"), Mapping)
        else None
    )
    conn_caps = (
        entry.connection_caps
        if entry.connection_caps is not CAPABILITY_OVERRIDE_UNSET
        else entry.full_capabilities.get("connection")
    )
    transfer_caps = (
        conn_caps.get("transfer")
        if isinstance(conn_caps, Mapping) and isinstance(conn_caps.get("transfer"), Mapping)
        else None
    )
    return fork_caps, transfer_caps


# ---------------------------------------------------------------------------
# Generic OpenSolMachineRuntime (Zero Vendor Hardcoding)
# ---------------------------------------------------------------------------


class OpenSolMachineRuntime:
    """Single generic OpenSOL runtime serving every backend discovered by ``opensol``.

    Maintains:
    - Registered ``MachineBackendProfile`` templates by ``profile_id`` and default
      per-``backend`` profiles, plus isolated per-``machine_id`` overrides.
    - Pooled ``opensol.AsyncBackend`` handles keyed by
      ``(profile_id, credential_fingerprint)`` with explicit eviction on
      credential rotation or ``POST /v3/revocations``.
    - Locally managed Tier-2 daemon subprocesses for ``daemon_dial.mode == "local_uds"``.
    - Optional ``PortableSnapshotBackend`` & ``ArtifactStore`` for filesystem-only
      snapshots and OpenSOL O4 ``Connection.transfer`` <-> ``ArtifactStore`` bridging.
    """

    def __init__(
        self,
        *,
        profiles: Mapping[str, MachineBackendProfile] | None = None,
        opensol_module: Any | None = None,
        snapshot_backend: PortableSnapshotBackend | None = None,
        artifact_store: ArtifactStore | None = None,
        readiness_poll_interval: float = 0.25,
        default_lease_keepalive_interval: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        default_local_root: str | None = None,
        default_oar_sessions_root: str | None = None,
        default_daemon_binary: str = "kaly-machine",
        default_daemon_args: tuple[str, ...] = (),
        on_lease_heartbeat: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._opensol_resolved: bool = opensol_module is not None
        self._opensol_cache: Any | None = opensol_module
        self._snapshot_backend = snapshot_backend
        self._artifact_store = artifact_store
        self._readiness_poll_interval = max(0.01, readiness_poll_interval)
        self._default_lease_keepalive_interval = max(1.0, default_lease_keepalive_interval)
        self._custom_http_client: httpx.AsyncClient | None = http_client
        self._http = ManagedAsyncClient(
            client=http_client,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
        self._default_local_root = default_local_root
        self._default_oar_sessions_root = default_oar_sessions_root
        self._default_daemon_binary = default_daemon_binary.strip() or "kaly-machine"
        self._default_daemon_args = tuple(default_daemon_args)
        self._on_lease_heartbeat = on_lease_heartbeat

        self._profiles_by_id: dict[str, MachineBackendProfile] = {}
        self._default_profile_by_backend: dict[str, MachineBackendProfile] = {}
        self._profiles_by_machine: dict[str, MachineBackendProfile] = {}
        self._machine_scope: dict[str, tuple[str | None, str | None]] = {}
        self._boot_profile_ids: set[str] = set()
        self._boot_profile_fingerprints: dict[str, str] = {}
        self._boot_default_backends: set[str] = set()
        self._shared_profile_ids: set[str] = set()
        self._shared_default_backends: set[str] = set()
        self._daemon_caps_by_machine: dict[str, tuple[DaemonCapabilities, str, str]] = {}
        self._process_pty_gen: int = 0
        self._process_pty_by_key: dict[tuple[str, str], tuple[bool, int]] = {}
        self._process_pty_mut_gen_by_key: dict[tuple[str, str], int] = {}

        if profiles is not None:
            for key, prof in profiles.items():
                self.register_profile(
                    prof,
                    default_for_backend=(key == prof.backend),
                    boot_registered=True,
                )

        # Pooled AsyncBackend handles keyed by (profile_id, credential_fingerprint).
        self._backend_pool: dict[tuple[str, str], _PooledBackendEntry] = {}
        self._active_leases_by_machine: dict[str, int] = {}
        self._daemon_lock = asyncio.Lock()
        self._daemon_procs: dict[str, ManagedDaemon] = {}
        self._ssh_forward_procs: dict[str, ManagedSshForward] = {}

    # ------------------------------------------------------------------
    # OpenSOL Discovery & Capability Introspection (O3)
    # ------------------------------------------------------------------

    def _require_opensol(self) -> Any:
        if not self._opensol_resolved:
            self._opensol_resolved = True
            try:
                self._opensol_cache = importlib.import_module("opensol")
            except ImportError as exc:
                self._opensol_cache = None
                raise MachineUnavailableError(
                    "OpenSOL Python package ('opensol') is not installed",
                    details={"error": str(exc)},
                ) from exc
        if self._opensol_cache is None:
            raise MachineUnavailableError("OpenSOL Python package ('opensol') is not installed")
        return self._opensol_cache

    def list_backends(self) -> list[dict[str, Any]]:
        """Return OpenSOL ``list_backends()`` descriptors (pure local zero I/O)."""
        opensol_mod = self._require_opensol()
        raw = opensol_mod.list_backends()
        return [dict(item) for item in raw]

    def supports_backend(self, backend_type: str) -> bool:
        """Return True iff ``backend_type`` is known to OpenSOL or has a registered profile."""
        if backend_type in self._default_profile_by_backend:
            return True
        if any(p.backend == backend_type for p in self._profiles_by_id.values()):
            return True
        try:
            descriptors = self.list_backends()
        except MachineError:
            return False
        return any(str(d.get("backend") or "") == backend_type for d in descriptors)

    def _descriptor_for_backend(self, backend_type: str) -> dict[str, Any] | None:
        try:
            for desc in self.list_backends():
                if str(desc.get("backend") or "") == backend_type:
                    return desc
        except MachineError:
            return None
        return None

    def register_profile(
        self,
        profile: MachineBackendProfile,
        *,
        default_for_backend: bool = False,
        boot_registered: bool = False,
    ) -> None:
        """Register a shared ``MachineBackendProfile`` and evict stale handles on rotation."""
        new_fp = _credential_fingerprint(profile)
        new_boot_fp = _boot_profile_fingerprint(profile)
        existing = self._profiles_by_id.get(profile.profile_id)
        prev_default = self._default_profile_by_backend.get(profile.backend)
        if boot_registered:
            self._boot_profile_ids.add(profile.profile_id)
            # Update the boot snapshot BEFORE evicting old_fp so stale per-machine bindings
            # carrying old credentials or old daemon_dial are no longer treated as boot matches.
            self._boot_profile_fingerprints[profile.profile_id] = new_boot_fp
        elif profile.profile_id in self._boot_profile_ids:
            # Non-boot replacement demotes a previously boot-registered profile_id so it is
            # treated as a normal evictable runtime profile.
            self._boot_profile_ids.discard(profile.profile_id)
            self._boot_profile_fingerprints.pop(profile.profile_id, None)
        self._profiles_by_id[profile.profile_id] = profile
        self._shared_profile_ids.add(profile.profile_id)
        if default_for_backend:
            self._default_profile_by_backend[profile.backend] = profile
            self._shared_default_backends.add(profile.backend)
            if boot_registered:
                self._boot_default_backends.add(profile.backend)
        else:
            if prev_default is not None and prev_default.profile_id == profile.profile_id:
                self._default_profile_by_backend[profile.backend] = profile

        existing_changed = (
            existing is not None and _boot_profile_fingerprint(existing) != new_boot_fp
        )
        default_changed = default_for_backend and (
            prev_default is None
            or prev_default.profile_id != profile.profile_id
            or _boot_profile_fingerprint(prev_default) != new_boot_fp
        )
        if existing is not None:
            old_fp = _credential_fingerprint(existing)
            if old_fp != new_fp:
                self.evict_credentials(
                    profile_id=profile.profile_id,
                    credential_fingerprint=old_fp,
                )
            if existing_changed:
                old_boot_fp = _boot_profile_fingerprint(existing)
                for mid, bound_prof in list(self._profiles_by_machine.items()):
                    if bound_prof.profile_id == existing.profile_id and (
                        _boot_profile_fingerprint(bound_prof) == old_boot_fp
                        or (
                            existing.daemon_dial != profile.daemon_dial
                            and bound_prof.daemon_dial == existing.daemon_dial
                            and _credential_fingerprint(bound_prof) == old_fp
                        )
                    ):
                        self._daemon_caps_by_machine.pop(mid, None)
                        if _credential_fingerprint(bound_prof) == old_fp and old_fp == new_fp:
                            self._profiles_by_machine[mid] = profile
        if existing_changed or default_changed:
            # Invalidate cached daemon caps for unbound machines resolved through shared/default
            # profiles whenever the shared profile or backend default changes.
            for mid in list(self._daemon_caps_by_machine):
                if mid not in self._profiles_by_machine:
                    self._daemon_caps_by_machine.pop(mid, None)

    def _bump_process_pty_mut_gen(self, key: tuple[str, str]) -> int:
        self._process_pty_gen += 1
        gen = self._process_pty_gen
        if key in self._process_pty_mut_gen_by_key:
            del self._process_pty_mut_gen_by_key[key]
        elif len(self._process_pty_mut_gen_by_key) >= 4096:
            oldest = next(iter(self._process_pty_mut_gen_by_key))
            self._process_pty_mut_gen_by_key.pop(oldest, None)
        self._process_pty_mut_gen_by_key[key] = gen
        return gen

    def snapshot_process_pty_gen(self) -> int:
        """Return the current monotonic generation counter for the process PTY hint cache."""
        return self._process_pty_gen

    def get_process_pty(self, machine_id: str, pid: str) -> bool | None:
        """Return the cached ``pty`` hint for ``(machine_id, pid)`` if tracked."""
        entry = self._process_pty_by_key.get((machine_id, pid))
        return entry[0] if entry is not None else None

    def record_process_pty(
        self,
        machine_id: str,
        pid: str,
        pty: bool,
        *,
        if_not_modified_since_gen: int | None = None,
    ) -> None:
        """Cache ``(machine_id, pid) -> pty`` with monotonic generation & bounded LRU cap.

        Authoritative mutations (``spawn``, where ``if_not_modified_since_gen is None``) bump
        ``_process_pty_mut_gen_by_key`` and store ``(pty, new_gen)`` so PID-reuse races are
        protected against older in-flight ``wait()`` / ``kill()`` / ``inspect()`` / ``list()``
        responses.

        Read-only observations (``list()`` / ``inspect()``, where ``if_not_modified_since_gen``
        is provided) ignore stale responses after any newer authoritative mutation or newer
        observation and never bump ``_process_pty_mut_gen_by_key`` or advance ``entry_gen``
        above ``if_not_modified_since_gen``, so concurrent ``wait()`` / ``kill()`` /
        ``prune_process_pty()`` evictions are never defeated.
        """
        key = (machine_id, pid)
        if if_not_modified_since_gen is not None:
            last_mut = self._process_pty_mut_gen_by_key.get(key)
            if last_mut is not None and last_mut > if_not_modified_since_gen:
                return
            existing = self._process_pty_by_key.get(key)
            if existing is not None and (
                existing[0] == pty or existing[1] > if_not_modified_since_gen
            ):
                return
            entry_gen = if_not_modified_since_gen
        else:
            entry_gen = self._bump_process_pty_mut_gen(key)
        if key in self._process_pty_by_key:
            del self._process_pty_by_key[key]
        elif len(self._process_pty_by_key) >= 4096:
            oldest = next(iter(self._process_pty_by_key))
            self._process_pty_by_key.pop(oldest, None)
        self._process_pty_by_key[key] = (pty, entry_gen)

    def forget_process_pty(
        self,
        machine_id: str,
        pid: str,
        *,
        before_gen: int | None = None,
    ) -> None:
        """Remove a completed/killed process from the PTY hint cache & record a tombstone gen."""
        key = (machine_id, pid)
        if before_gen is not None:
            last_mut = self._process_pty_mut_gen_by_key.get(key)
            if last_mut is not None and last_mut > before_gen:
                return
        self._process_pty_by_key.pop(key, None)
        self._bump_process_pty_mut_gen(key)

    def prune_process_pty(
        self,
        machine_id: str,
        active_pids: Collection[str],
        *,
        before_gen: int | None = None,
    ) -> None:
        """Remove vanished PIDs for ``machine_id`` absent from an unfiltered ``pm.list()``.

        When ``before_gen`` is supplied (snapshotted before ``await pm.list()``), entries
        recorded after ``before_gen`` (e.g., from a concurrent ``pm.spawn()``) are preserved.
        """
        active_set = set(active_pids)
        for key in [
            k
            for k, (_pty, gen) in self._process_pty_by_key.items()
            if k[0] == machine_id
            and k[1] not in active_set
            and (before_gen is None or gen <= before_gen)
        ]:
            self._process_pty_by_key.pop(key, None)
            self._bump_process_pty_mut_gen(key)

    def _is_boot_profile_match(self, profile: MachineBackendProfile) -> bool:
        """Return True only if ``profile`` matches the full boot-registered profile snapshot."""
        return (
            profile.profile_id in self._boot_profile_ids
            and _boot_profile_fingerprint(profile)
            == self._boot_profile_fingerprints.get(profile.profile_id)
        )

    def _evict_orphaned_pool_entry(self, profile: MachineBackendProfile) -> None:
        """Evict ``(profile_id, fp)`` from pool if no binding or shared profile uses it."""
        fp = _credential_fingerprint(profile)
        key = (profile.profile_id, fp)
        if key not in self._backend_pool:
            return
        shared = self._profiles_by_id.get(profile.profile_id)
        if shared is not None and _credential_fingerprint(shared) == fp:
            return
        for remaining in self._profiles_by_machine.values():
            if (
                remaining.profile_id == profile.profile_id
                and _credential_fingerprint(remaining) == fp
            ):
                return
        self._backend_pool.pop(key, None)

    def bind_machine_profile(
        self,
        machine_id: str,
        profile: MachineBackendProfile,
        *,
        namespace: str | None = None,
        resource_group_id: str | None = None,
    ) -> None:
        """Bind a per-machine ephemeral profile without disturbing unrelated machines/profiles."""
        new_fp = _credential_fingerprint(profile)
        existing = self._profiles_by_machine.get(machine_id)
        self._profiles_by_machine[machine_id] = profile
        if namespace is not None or resource_group_id is not None:
            prev_ns, prev_rg = self._machine_scope.get(machine_id, (None, None))
            self._machine_scope[machine_id] = (
                namespace if namespace is not None else prev_ns,
                resource_group_id if resource_group_id is not None else prev_rg,
            )
        if existing is None or _boot_profile_fingerprint(existing) != _boot_profile_fingerprint(
            profile
        ):
            self._daemon_caps_by_machine.pop(machine_id, None)
        if existing is not None and (
            existing.profile_id,
            _credential_fingerprint(existing),
        ) != (profile.profile_id, new_fp):
            self._evict_orphaned_pool_entry(existing)

    def _evict_machine_bindings_and_pool(
        self,
        *,
        profile_id: str | None = None,
        credential_fingerprint: str | None = None,
        resource_group_ids: Sequence[str] | None = None,
        machine_ids: Sequence[str] | None = None,
        namespace: str | None = None,
        preserve_gc_profiles: bool = False,
    ) -> int:
        has_scope_filter = any(
            x is not None
            for x in (
                profile_id,
                credential_fingerprint,
                resource_group_ids,
                machine_ids,
                namespace,
            )
        )
        has_tenant_scope = any(
            x is not None for x in (resource_group_ids, machine_ids, namespace)
        )
        rg_set = set(resource_group_ids) if resource_group_ids is not None else set()
        mid_set = set(machine_ids) if machine_ids is not None else set()

        if not has_scope_filter:
            count = len(self._backend_pool)
            self._backend_pool.clear()
            self._daemon_caps_by_machine.clear()
            if not preserve_gc_profiles:
                for mid in [
                    k
                    for k, p in self._profiles_by_machine.items()
                    if not self._is_boot_profile_match(p)
                ]:
                    self._profiles_by_machine.pop(mid, None)
                    self._machine_scope.pop(mid, None)
                for mid in [
                    k for k in self._machine_scope if k not in self._profiles_by_machine
                ]:
                    self._machine_scope.pop(mid, None)
                for pid in [
                    k
                    for k, p in self._profiles_by_id.items()
                    if not self._is_boot_profile_match(p)
                ]:
                    self._profiles_by_id.pop(pid, None)
                    self._shared_profile_ids.discard(pid)
                for btype in [
                    k
                    for k, p in self._default_profile_by_backend.items()
                    if not self._is_boot_profile_match(p)
                ]:
                    self._default_profile_by_backend.pop(btype, None)
                    self._shared_default_backends.discard(btype)
            return count

        # Identify affected machines & (profile_id, fingerprint) pool keys inside the scope.
        affected_mids: set[str] = set()
        affected_pool_keys: set[tuple[str, str]] = set()
        affected_profile_ids: set[str] = set()

        for mid, prof in self._profiles_by_machine.items():
            m_ns, m_rg = self._machine_scope.get(mid, (None, None))
            if profile_id is not None and prof.profile_id != profile_id:
                continue
            if (
                credential_fingerprint is not None
                and _credential_fingerprint(prof) != credential_fingerprint
            ):
                continue
            if has_tenant_scope:
                in_tenant_scope = (
                    (m_rg is not None and m_rg in rg_set)
                    or (mid in mid_set)
                    or (namespace is not None and m_ns == namespace)
                )
                if not in_tenant_scope:
                    continue
            affected_mids.add(mid)
            affected_pool_keys.add((prof.profile_id, _credential_fingerprint(prof)))
            affected_profile_ids.add(prof.profile_id)

        # Also match direct profile_id / credential_fingerprint filters in pool & profile caches.
        if not has_tenant_scope:
            for key in list(self._backend_pool):
                if (profile_id is None or key[0] == profile_id) and (
                    credential_fingerprint is None or key[1] == credential_fingerprint
                ):
                    affected_pool_keys.add(key)
            for pid, prof in self._profiles_by_id.items():
                if (profile_id is None or pid == profile_id) and (
                    credential_fingerprint is None
                    or _credential_fingerprint(prof) == credential_fingerprint
                ):
                    affected_profile_ids.add(pid)
            for prof in self._default_profile_by_backend.values():
                if (profile_id is None or prof.profile_id == profile_id) and (
                    credential_fingerprint is None
                    or _credential_fingerprint(prof) == credential_fingerprint
                ):
                    affected_profile_ids.add(prof.profile_id)

        evicted = 0
        for key in list(affected_pool_keys):
            if self._backend_pool.pop(key, None) is not None:
                evicted += 1

        # Invalidate cached remote daemon capabilities for all affected machines, explicitly
        # named machine_ids, and unbound machines resolved through shared/default profiles
        # (all unbound machines on direct profile/fingerprint eviction, or matching-tenant
        # unbound machines on namespace/RG eviction).
        for mid in affected_mids | mid_set:
            self._daemon_caps_by_machine.pop(mid, None)
        for mid in list(self._daemon_caps_by_machine):
            if mid not in self._profiles_by_machine:
                if not has_tenant_scope:
                    self._daemon_caps_by_machine.pop(mid, None)
                else:
                    m_ns, m_rg = self._machine_scope.get(mid, (None, None))
                    if (m_rg is not None and m_rg in rg_set) or (
                        namespace is not None and m_ns == namespace
                    ):
                        self._daemon_caps_by_machine.pop(mid, None)

        if not preserve_gc_profiles:
            for mid in affected_mids:
                prof = self._profiles_by_machine.get(mid)
                if prof is not None and not self._is_boot_profile_match(prof):
                    self._profiles_by_machine.pop(mid, None)
                    self._machine_scope.pop(mid, None)
                    self._daemon_caps_by_machine.pop(mid, None)
            # Scoped tenant revocations preserve explicitly registered shared/default profiles;
            # direct profile_id/fingerprint evictions drop non-boot shared/default profiles unless
            # the exact (profile_id, fingerprint) credential pair is still bound to a machine.
            still_bound_keys = {
                (p.profile_id, _credential_fingerprint(p))
                for p in self._profiles_by_machine.values()
            }
            for pid in affected_profile_ids:
                stored = self._profiles_by_id.get(pid)
                if stored is None:
                    continue
                if self._is_boot_profile_match(stored):
                    continue
                if has_tenant_scope and pid in self._shared_profile_ids:
                    continue
                stored_fp = _credential_fingerprint(stored)
                if (pid, stored_fp) in still_bound_keys:
                    continue
                if credential_fingerprint is None or stored_fp == credential_fingerprint:
                    self._profiles_by_id.pop(pid, None)
                    self._shared_profile_ids.discard(pid)
            for btype, prof in list(self._default_profile_by_backend.items()):
                if self._is_boot_profile_match(prof):
                    continue
                if has_tenant_scope and btype in self._shared_default_backends:
                    continue
                prof_fp = _credential_fingerprint(prof)
                if (
                    prof.profile_id in affected_profile_ids
                    and (prof.profile_id, prof_fp) not in still_bound_keys
                    and (credential_fingerprint is None or prof_fp == credential_fingerprint)
                ):
                    self._default_profile_by_backend.pop(btype, None)
                    self._shared_default_backends.discard(btype)

        return evicted

    def evict_credentials(
        self,
        *,
        profile_id: str | None = None,
        credential_fingerprint: str | None = None,
        resource_group_ids: Sequence[str] | None = None,
        machine_ids: Sequence[str] | None = None,
        namespace: str | None = None,
        preserve_gc_profiles: bool = False,
    ) -> int:
        """Evict pooled ``AsyncBackend`` handles and matching ephemeral profiles cleanly.

        Never wipes boot-registered structural profiles or unrelated tenants' bindings.
        When ``preserve_gc_profiles=True`` (Stage-3 tombstones), evicts pooled handles
        immediately while retaining machine profile bindings until physical ``destroy()``
        confirms deletion.
        """
        return self._evict_machine_bindings_and_pool(
            profile_id=profile_id,
            credential_fingerprint=credential_fingerprint,
            resource_group_ids=resource_group_ids,
            machine_ids=machine_ids,
            namespace=namespace,
            preserve_gc_profiles=preserve_gc_profiles,
        )

    def evict_all(self, *, preserve_gc_profiles: bool = False) -> int:
        """Evict all pooled ``AsyncBackend`` handles and ephemeral non-boot cached profiles."""
        return self._evict_machine_bindings_and_pool(
            preserve_gc_profiles=preserve_gc_profiles,
        )

    def resolve_idle_stop_ttl(
        self,
        machine_id: str,
        backend_type: str,
        *,
        profile_id: str | None = None,
        default_ttl: int = 900,
    ) -> int:
        """Return effective ``idle_stop_ttl_seconds`` for ``machine_id`` (public helper)."""
        prof = self._profiles_by_machine.get(machine_id)
        if prof is None and profile_id:
            prof = self._profiles_by_id.get(profile_id)
        if prof is None:
            prof = self._default_profile_by_backend.get(backend_type)
        if prof is not None and prof.idle_stop_ttl_seconds > 0:
            return prof.idle_stop_ttl_seconds
        return default_ttl

    def min_idle_stop_ttl(
        self,
        backend_types: Sequence[str],
        *,
        default_ttl: int = 900,
    ) -> int:
        """Return minimum effective ``idle_stop_ttl_seconds`` across eligible ``backend_types``."""
        eligible = set(backend_types)
        min_ttl = default_ttl
        for prof in (
            *self._profiles_by_machine.values(),
            *self._profiles_by_id.values(),
            *self._default_profile_by_backend.values(),
        ):
            if prof.backend in eligible and prof.idle_stop_ttl_seconds > 0:
                min_ttl = min(min_ttl, prof.idle_stop_ttl_seconds)
        return max(1, min_ttl)

    @property
    def pool_size(self) -> int:
        """Number of currently pooled ``(profile_id, credential_fingerprint)`` entries."""
        return len(self._backend_pool)

    @property
    def process_pty_cache_size(self) -> int:
        """Number of active ``(machine_id, pid) -> pty`` entries currently cached."""
        return len(self._process_pty_by_key)

    def has_active_lease(self, machine_id: str) -> bool:
        """Return True if at least one in-flight ``MachineLease`` is active for ``machine_id``."""
        return self._active_leases_by_machine.get(machine_id, 0) > 0

    def set_lease_heartbeat_callback(
        self, callback: Callable[[str], Awaitable[None]] | None
    ) -> None:
        """Attach or clear a callback invoked periodically while a lease is held."""
        self._on_lease_heartbeat = callback

    def _resolve_profile(
        self,
        backend_type: str,
        *,
        machine_id: str | None = None,
        profile_id: str | None = None,
        explicit: MachineBackendProfile | None = None,
        ownership_mode: MachineOwnershipMode | None = None,
    ) -> MachineBackendProfile:
        if explicit is not None:
            if explicit.backend != backend_type:
                raise MachineConfigError(
                    f"Profile '{explicit.profile_id}' targets '{explicit.backend}', "
                    f"expected '{backend_type}'"
                )
            return explicit
        if machine_id and machine_id in self._profiles_by_machine:
            prof = self._profiles_by_machine[machine_id]
            if prof.backend == backend_type:
                return prof
        if profile_id and profile_id in self._profiles_by_id:
            prof = self._profiles_by_id[profile_id]
            if prof.backend == backend_type:
                return prof
        if backend_type in self._default_profile_by_backend:
            return self._default_profile_by_backend[backend_type]
        if backend_type == "local" and (
            self._default_local_root
            or self._default_oar_sessions_root
            or self._default_daemon_binary != "kaly-machine"
            or bool(self._default_daemon_args)
        ):
            return MachineBackendProfile(
                profile_id=profile_id or "local-default",
                backend="local",
                ownership_mode=ownership_mode or "managed",
                daemon_dial=DaemonDialConfig(
                    mode="local_uds",
                    port=None,
                    daemon_binary=self._default_daemon_binary,
                    daemon_args=self._default_daemon_args,
                    oar_sessions_root=self._default_oar_sessions_root,
                ),
                local_root=self._default_local_root,
            )
        return MachineBackendProfile(
            profile_id=profile_id or f"{backend_type}-default",
            backend=backend_type,
            ownership_mode=ownership_mode or "managed",
        )

    def _build_backend_config(
        self,
        opensol_mod: Any,
        backend_name: str,
        config_dict: Mapping[str, Any],
    ) -> Any:
        payload = {"backend": backend_name, "config": dict(config_dict)}
        try:
            return opensol_mod.BackendConfig.from_dict(payload)
        except Exception as exc:
            raise MachineConfigError(
                f"Failed to construct opensol BackendConfig for '{backend_name}': {exc}",
                details={"backend_type": backend_name},
            ) from exc

    def _build_sub_backend_config(
        self,
        opensol_mod: Any,
        raw: Mapping[str, Any],
        *,
        label: str,
    ) -> Any:
        if "backend" not in raw:
            raise MachineConfigError(
                f"{label} must specify a 'backend' key matching OpenSOL BackendConfig.from_dict"
            )
        payload = {
            "backend": str(raw["backend"]),
            "config": dict(raw.get("config") or {})
            if isinstance(raw.get("config"), Mapping)
            else {},
        }
        try:
            return opensol_mod.BackendConfig.from_dict(payload)
        except Exception as exc:
            raise MachineConfigError(
                f"Failed to construct OpenSOL {label} config: {exc}",
                details={"backend": payload["backend"]},
            ) from exc

    def _get_or_create_pooled_backend(
        self,
        profile: MachineBackendProfile,
    ) -> _PooledBackendEntry:
        """Return a pooled ``AsyncBackend`` keyed by ``(profile_id, credential_fingerprint)``."""
        opensol_mod = self._require_opensol()
        fp = _credential_fingerprint(profile)
        key = (profile.profile_id, fp)
        cached = self._backend_pool.get(key)
        if cached is not None:
            return cached

        cfg = self._build_backend_config(opensol_mod, profile.backend, profile.opensol_config)
        full_caps = dict(cfg.inspect_capabilities())

        conn_backend: Any | None = None
        conn_caps: Any = CAPABILITY_OVERRIDE_UNSET
        if profile.opensol_connection_config is not None:
            conn_cfg = self._build_sub_backend_config(
                opensol_mod,
                profile.opensol_connection_config,
                label="opensol_connection_config",
            )
            conn_full = dict(conn_cfg.inspect_capabilities())
            raw_cc = conn_full.get("connection")
            conn_caps = dict(raw_cc) if isinstance(raw_cc, Mapping) else None
            try:
                conn_backend = opensol_mod.AsyncBackend(conn_cfg)
            except Exception as exc:
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="build_connection_backend",
                    backend_type=profile.backend,
                    machine_id=profile.profile_id,
                    ownership_mode=profile.ownership_mode,
                ) from exc

        pm_cfg: Any | None = None
        pm_caps: Any = CAPABILITY_OVERRIDE_UNSET
        if profile.opensol_process_manager_config is not None:
            pm_cfg = self._build_sub_backend_config(
                opensol_mod,
                profile.opensol_process_manager_config,
                label="opensol_process_manager_config",
            )
            pm_full = dict(pm_cfg.inspect_capabilities())
            raw_pm = pm_full.get("process_manager")
            pm_caps = dict(raw_pm) if isinstance(raw_pm, Mapping) else None

        try:
            backend = opensol_mod.AsyncBackend(cfg)
        except Exception as exc:
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="build_backend",
                backend_type=profile.backend,
                machine_id=profile.profile_id,
                ownership_mode=profile.ownership_mode,
            ) from exc

        entry = _PooledBackendEntry(
            profile_id=profile.profile_id,
            credential_fingerprint=fp,
            backend_name=profile.backend,
            config=cfg,
            backend=backend,
            full_capabilities=full_caps,
            connection_backend=conn_backend,
            connection_caps=conn_caps,
            pm_config=pm_cfg,
            pm_caps=pm_caps,
        )
        # Evict only genuinely orphaned stale pooled handles for the same profile_id
        # (never wiping active sibling bindings or registered shared profiles sharing profile_id).
        for stale_key in [
            k for k in self._backend_pool if k[0] == profile.profile_id and k[1] != fp
        ]:
            stale_pid, stale_fp = stale_key
            shared = self._profiles_by_id.get(stale_pid)
            if shared is not None and _credential_fingerprint(shared) == stale_fp:
                continue
            if any(
                p.profile_id == stale_pid and _credential_fingerprint(p) == stale_fp
                for p in self._profiles_by_machine.values()
            ):
                continue
            self._backend_pool.pop(stale_key, None)
        self._backend_pool[key] = entry
        return entry

    def inspect_full_capabilities(
        self,
        backend_type: str,
        *,
        profile: MachineBackendProfile | None = None,
    ) -> tuple[dict[str, Any], Any, Any]:
        """Return ``(full_caps, conn_caps_override, pm_caps_override)`` with zero I/O."""
        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(backend_type, explicit=profile)
        conn_caps: Any = CAPABILITY_OVERRIDE_UNSET
        pm_caps: Any = CAPABILITY_OVERRIDE_UNSET

        # Prefer config.inspect_capabilities() when config constructs cleanly (handles Pueue etc.).
        try:
            cfg = self._build_backend_config(
                opensol_mod, resolved.backend, resolved.opensol_config
            )
            full_caps = dict(cfg.inspect_capabilities())
        except MachineConfigError:
            desc = self._descriptor_for_backend(backend_type)
            if desc is None:
                raise
            full_caps = {
                "backend_name": backend_type,
                "backend": dict(desc.get("capabilities") or {}),
                "sandbox_manager": desc.get("sandbox_manager"),
                "connection": desc.get("connection"),
                "process_manager": desc.get("process_manager"),
            }

        if resolved.opensol_connection_config is not None:
            conn_cfg = self._build_sub_backend_config(
                opensol_mod,
                resolved.opensol_connection_config,
                label="opensol_connection_config",
            )
            raw_cc = conn_cfg.inspect_capabilities().get("connection")
            conn_caps = dict(raw_cc) if isinstance(raw_cc, Mapping) else None

        if resolved.opensol_process_manager_config is not None:
            pm_cfg = self._build_sub_backend_config(
                opensol_mod,
                resolved.opensol_process_manager_config,
                label="opensol_process_manager_config",
            )
            raw_pm = pm_cfg.inspect_capabilities().get("process_manager")
            pm_caps = dict(raw_pm) if isinstance(raw_pm, Mapping) else None

        return full_caps, conn_caps, pm_caps

    def capabilities(
        self,
        backend_type: str,
        *,
        profile: MachineBackendProfile | None = None,
        profile_id: str | None = None,
        ownership_mode: MachineOwnershipMode | None = None,
        machine_id: str | None = None,
    ) -> MachineCapabilities:
        """Project immutable static ``MachineCapabilities`` (zero I/O)."""
        resolved = self._resolve_profile(
            backend_type,
            machine_id=machine_id,
            profile_id=profile_id,
            explicit=profile,
            ownership_mode=ownership_mode,
        )
        full_caps, conn_override, pm_override = self.inspect_full_capabilities(
            backend_type, profile=resolved
        )
        eff_ownership = ownership_mode or resolved.ownership_mode
        resolved_fp = _boot_profile_fingerprint(resolved)
        cached_dc = self._daemon_caps_by_machine.get(machine_id) if machine_id else None
        daemon_caps_obj = (
            cached_dc[0] if cached_dc is not None and cached_dc[2] == resolved_fp else None
        )
        is_local_managed = self._is_local_managed_host(full_caps, resolved, eff_ownership)
        return project_machine_capabilities(
            full_caps,
            profile=resolved,
            ownership_mode=eff_ownership,
            connection_caps_override=conn_override,
            process_manager_caps_override=pm_override,
            daemon_caps=daemon_caps_obj.to_dict() if daemon_caps_obj is not None else None,
            local_workspace_managed=is_local_managed,
        )

    @staticmethod
    def _has_sandbox_manager(full_caps: Mapping[str, Any]) -> bool:
        backend_caps = full_caps.get("backend")
        if isinstance(backend_caps, Mapping):
            return backend_caps.get("sandboxes") is not None
        return full_caps.get("sandbox_manager") is not None

    @staticmethod
    def _is_local_managed_host(
        full_caps: Mapping[str, Any],
        profile: MachineBackendProfile,
        ownership_mode: MachineOwnershipMode,
    ) -> bool:
        """Predicate identifying a managed local workspace host without Layer-1 sandboxes.

        Pure capability/config predicate (zero vendor name checks):
        - ``ownership_mode == "managed"``
        - ``backend.sandboxes is None`` (no Layer-1 sandbox manager)
        - Local host signal: ``profile.local_root`` set, OR ``daemon_dial.mode == "local_uds"``,
          OR OpenSOL ``connection.cancellation == "request_target_termination"`` (direct OS child).
        """
        if ownership_mode != "managed":
            return False
        if OpenSolMachineRuntime._has_sandbox_manager(full_caps):
            return False
        if profile.local_root or profile.daemon_dial.mode == "local_uds":
            return True
        conn_caps = full_caps.get("connection")
        if isinstance(conn_caps, Mapping):
            return conn_caps.get("cancellation") == "request_target_termination"
        return False

    # ------------------------------------------------------------------
    # Honest Error Mapping (managed vs attached)
    # ------------------------------------------------------------------

    def _map_opensol_error(
        self,
        exc: Exception,
        opensol_mod: Any,
        *,
        operation: str,
        backend_type: str,
        machine_id: str,
        ownership_mode: MachineOwnershipMode,
    ) -> MachineError:
        if isinstance(exc, MachineError):
            return exc
        if match_error_class(exc, opensol_mod, "UnsupportedError"):
            return MachineUnsupportedError(
                f"Operation '{operation}' is unsupported on '{machine_id}' ({backend_type}): {exc}",
                details={"machine_id": machine_id, "backend_type": backend_type},
            )
        if match_error_class(exc, opensol_mod, "InvalidArgumentError"):
            return MachineConfigError(
                f"Invalid configuration/argument for '{backend_type}' during {operation}: {exc}",
                details={"machine_id": machine_id, "backend_type": backend_type},
            )
        if match_error_class(exc, opensol_mod, "NotFoundError"):
            if ownership_mode == "attached":
                return MachineUnavailableError(
                    f"Attached machine '{machine_id}' ({backend_type}) is currently unreachable "
                    f"during {operation}: {exc}",
                    details={
                        "machine_id": machine_id,
                        "backend_type": backend_type,
                        "ownership_mode": "attached",
                    },
                )
            return MachineLostError(
                f"Managed machine '{machine_id}' ({backend_type}) disappeared during "
                f"{operation}: {exc}",
                details={
                    "machine_id": machine_id,
                    "backend_type": backend_type,
                    "ownership_mode": "managed",
                },
            )
        return MachineUnavailableError(
            f"OpenSOL '{backend_type}' error during {operation} for '{machine_id}': {exc}",
            details={
                "machine_id": machine_id,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "error_type": type(exc).__name__,
            },
        )

    async def _map_ambiguous_not_found(
        self,
        exc: Exception,
        opensol_mod: Any,
        *,
        handle: MachineHandle,
        sandbox: Any | None,
        operation: str,
        file_not_found_on_alive: bool = False,
    ) -> Exception:
        """Disambiguate ``NotFoundError`` on non-lifecycle calls (exec/transfer/process).

        Only maps to ``MachineLostError`` (410) when the managed sandbox/workspace itself
        is confirmed missing; otherwise raises ``FileNotFoundError`` (file ops) or
        ``MachineConfigError`` (400) when the target resource inside a live machine is absent.
        """
        if not match_error_class(exc, opensol_mod, "NotFoundError"):
            return self._map_opensol_error(
                exc,
                opensol_mod,
                operation=operation,
                backend_type=handle.backend_type,
                machine_id=handle.machine_id,
                ownership_mode=handle.ownership_mode,
            )

        if sandbox is not None:
            try:
                info = await sandbox.inspect()
                state = str(getattr(info, "state", ""))
                if state in _TERMINAL_LOST_STATES:
                    if handle.ownership_mode == "attached":
                        return MachineUnavailableError(
                            f"Attached machine '{handle.machine_id}' entered state '{state}'",
                            details={"machine_id": handle.machine_id, "state": state},
                        )
                    return MachineLostError(
                        f"Managed machine '{handle.machine_id}' entered terminal state '{state}'",
                        details={"machine_id": handle.machine_id, "state": state},
                    )
            except Exception as inspect_exc:
                if match_error_class(inspect_exc, opensol_mod, "NotFoundError"):
                    if handle.ownership_mode == "attached":
                        return MachineUnavailableError(
                            f"Attached machine '{handle.machine_id}' ({handle.backend_type}) "
                            f"is unreachable during {operation}: {inspect_exc}",
                            details={
                                "machine_id": handle.machine_id,
                                "backend_type": handle.backend_type,
                                "ownership_mode": "attached",
                            },
                        )
                    return MachineLostError(
                        f"Managed machine '{handle.machine_id}' ({handle.backend_type}) "
                        f"disappeared during {operation}: {inspect_exc}",
                        details={
                            "machine_id": handle.machine_id,
                            "backend_type": handle.backend_type,
                            "ownership_mode": "managed",
                        },
                    )
                return self._map_opensol_error(
                    inspect_exc,
                    opensol_mod,
                    operation=f"{operation}.verify_sandbox",
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                    ownership_mode=handle.ownership_mode,
                )
        elif (
            handle.ownership_mode == "managed"
            and handle.local_layout
            and "workspace_dir" in handle.local_layout
        ):
            if not await anyio.to_thread.run_sync(
                os.path.isdir, handle.local_layout["workspace_dir"]
            ):
                return MachineLostError(
                    f"Managed local machine '{handle.machine_id}' workspace directory disappeared",
                    details={"machine_id": handle.machine_id},
                )

        if file_not_found_on_alive:
            return FileNotFoundError(
                f"Path not found during {operation} on '{handle.machine_id}': {exc}"
            )
        return MachineConfigError(
            f"Target not found during {operation} on '{handle.machine_id}': {exc}",
            details={
                "machine_id": handle.machine_id,
                "backend_type": handle.backend_type,
                "operation": operation,
            },
        )

    # ------------------------------------------------------------------
    # Internal Sandbox & Connection Binding Helpers
    # ------------------------------------------------------------------

    def _open_connection(
        self,
        opensol_mod: Any,
        entry: _PooledBackendEntry,
        sandbox_ref: Any | None,
        *,
        machine_id: str = "",
        ownership_mode: MachineOwnershipMode = "managed",
    ) -> Any:
        """Open an OpenSOL ``AsyncConnection`` honoring ``backend.connection`` routing mode."""
        try:
            if entry.connection_backend is not None:
                return opensol_mod.AsyncConnection(entry.connection_backend)
            backend_caps = entry.full_capabilities.get("backend")
            conn_req = (
                backend_caps.get("connection") if isinstance(backend_caps, Mapping) else None
            )
            if conn_req == "required":
                if sandbox_ref is None:
                    raise MachineConfigError(
                        f"Backend '{entry.backend_name}' requires a SandboxRef target "
                        "for Connection"
                    )
                return opensol_mod.AsyncConnection(entry.backend, target=sandbox_ref)
            if conn_req == "forbidden":
                return opensol_mod.AsyncConnection(entry.backend)
            raise MachineUnsupportedError(
                f"Backend '{entry.backend_name}' has no Connection capability and no "
                "opensol_connection_config was supplied"
            )
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="open_connection",
                backend_type=entry.backend_name,
                machine_id=machine_id or entry.profile_id,
                ownership_mode=ownership_mode,
            ) from exc

    def _open_process_manager(
        self,
        opensol_mod: Any,
        entry: _PooledBackendEntry,
        sandbox_ref: Any | None,
        connection: Any | None,
        *,
        machine_id: str = "",
        ownership_mode: MachineOwnershipMode = "managed",
    ) -> Any:
        """Open an OpenSOL ``AsyncProcessManager`` when capability-supported or composed."""
        try:
            if entry.pm_config is not None:
                pm_backend_caps = entry.pm_config.capabilities()
                if pm_backend_caps.get("connection_dependency") == "required":
                    if connection is None:
                        raise MachineConfigError(
                            "Composed ProcessManager requires an active Connection"
                        )
                    return opensol_mod.AsyncProcessManager(entry.pm_config, connection=connection)
                if pm_backend_caps.get("processes") == "required":
                    return opensol_mod.AsyncProcessManager(entry.pm_config, target=sandbox_ref)
                return opensol_mod.AsyncProcessManager(entry.pm_config)

            backend_caps = entry.full_capabilities.get("backend")
            proc_req = (
                backend_caps.get("processes") if isinstance(backend_caps, Mapping) else None
            )
            if proc_req == "required":
                return opensol_mod.AsyncProcessManager(entry.backend, target=sandbox_ref)
            if proc_req == "forbidden":
                return opensol_mod.AsyncProcessManager(entry.backend)
            raise MachineUnsupportedError(
                f"Backend '{entry.backend_name}' does not support Layer-3 ProcessManager"
            )
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="open_process_manager",
                backend_type=entry.backend_name,
                machine_id=machine_id or entry.profile_id,
                ownership_mode=ownership_mode,
            ) from exc

    async def _compensate_delete(self, sandbox: Any, *, machine_id: str, reason: str) -> None:
        try:
            await sandbox.delete()
        except Exception:
            logger.warning("Compensating delete (%s) failed for machine %s", reason, machine_id)

    async def _poll_sandbox_running(
        self,
        sandbox: Any,
        opensol_mod: Any,
        *,
        timeout_seconds: float,
        backend_type: str,
        machine_id: str,
        ownership_mode: MachineOwnershipMode,
        compensate_delete: bool,
        start_if_stopped: bool = False,
    ) -> Any:
        started_from_poll = False
        try:
            async with asyncio.timeout(timeout_seconds):
                while True:
                    info = await sandbox.inspect()
                    state = str(getattr(info, "state", ""))
                    if state == "running":
                        return info
                    if state == "stopped" and start_if_stopped and not started_from_poll:
                        started_from_poll = True
                        await self._start_with_conflict_retry(
                            sandbox,
                            opensol_mod,
                            backend_type=backend_type,
                            machine_id=machine_id,
                            ownership_mode=ownership_mode,
                        )
                        continue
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
                        if ownership_mode == "attached":
                            raise MachineUnavailableError(
                                f"Attached machine '{machine_id}' is in state '{state}'",
                                details={"machine_id": machine_id, "state": state},
                            )
                        raise MachineLostError(
                            f"Managed machine '{machine_id}' entered terminal state '{state}'",
                            details={"machine_id": machine_id, "state": state},
                        )
                    await asyncio.sleep(self._readiness_poll_interval)
        except TimeoutError as exc:
            if compensate_delete:
                await self._compensate_delete(sandbox, machine_id=machine_id, reason="timeout")
            raise MachineUnavailableError(
                f"Timed out after {timeout_seconds:.1f}s waiting for machine "
                f"'{machine_id}' to reach running state",
                details={"machine_id": machine_id, "backend_type": backend_type},
            ) from exc
        except MachineError:
            raise
        except Exception as exc:
            if compensate_delete:
                await self._compensate_delete(sandbox, machine_id=machine_id, reason="error")
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="readiness_poll",
                backend_type=backend_type,
                machine_id=machine_id,
                ownership_mode=ownership_mode,
            ) from exc

    async def _ensure_local_workspace_exists(self, handle: MachineHandle) -> Mapping[str, str]:
        if not handle.local_layout or "workspace_dir" not in handle.local_layout:
            raise MachineConfigError(
                f"Machine '{handle.machine_id}' is missing local_layout.workspace_dir"
            )
        workspace = handle.local_layout["workspace_dir"]
        if not await anyio.to_thread.run_sync(os.path.isdir, workspace):
            raise MachineLostError(
                f"Managed local machine '{handle.machine_id}' workspace directory no longer exists",
                details={"machine_id": handle.machine_id, "workspace_dir": workspace},
            )
        return handle.local_layout

    async def _ensure_sandbox_started_and_running(
        self,
        sandbox: Any,
        opensol_mod: Any,
        *,
        timeout_seconds: float,
        backend_type: str,
        machine_id: str,
        ownership_mode: MachineOwnershipMode,
        compensate_delete: bool,
    ) -> Any:
        """Start a newly created/forked sandbox if OpenSOL leaves it ``stopped``, then poll."""
        try:
            info = await sandbox.inspect()
        except Exception as exc:
            if compensate_delete:
                await self._compensate_delete(sandbox, machine_id=machine_id, reason="inspect")
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="startup_inspect",
                backend_type=backend_type,
                machine_id=machine_id,
                ownership_mode=ownership_mode,
            ) from exc

        state = str(getattr(info, "state", ""))
        if state == "running":
            return info
        if state == "stopped":
            try:
                await sandbox.start()
            except Exception as exc:
                if compensate_delete:
                    await self._compensate_delete(sandbox, machine_id=machine_id, reason="start")
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="startup_start",
                    backend_type=backend_type,
                    machine_id=machine_id,
                    ownership_mode=ownership_mode,
                ) from exc
        return await self._poll_sandbox_running(
            sandbox,
            opensol_mod,
            timeout_seconds=timeout_seconds,
            backend_type=backend_type,
            machine_id=machine_id,
            ownership_mode=ownership_mode,
            compensate_delete=compensate_delete,
        )

    # ------------------------------------------------------------------
    # MachineLease: acquire() & release() (Design 04 §2.2, Overlay §6.1)
    # ------------------------------------------------------------------

    async def acquire(
        self,
        handle: MachineHandle,
        *,
        profile: MachineBackendProfile | None = None,
        enable_keepalive: bool = False,
        keepalive_interval_seconds: float | None = None,
    ) -> MachineLease:
        """Acquire a pooled ``MachineLease`` over ``handle``.

        - Transparently wakes stopped ``managed`` Layer-1 sandboxes (retrying once on
          ``ConflictError`` from concurrent Idle Stopper races, and polling directly when
          already ``pending``/``starting`` without issuing a redundant ``start()``).
        - When ``enable_keepalive=True``:
          - On O1 ``set_timeout`` sandboxes, inspects O5 ``expires_at`` to refresh early
            without ever shortening a longer active ``keep_awake`` window.
          - On ``ephemeral`` backends, protects against idle stopping via in-flight lease
            tracking and optional ``on_lease_heartbeat`` DB refresh.
        - ``lease.release()`` cancels ONLY this lease's keepalive task and never
          calls ``sandbox.stop()``.
        """
        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(
            handle.backend_type,
            machine_id=handle.machine_id,
            profile_id=handle.profile_id,
            explicit=profile,
            ownership_mode=handle.ownership_mode,
        )
        entry = self._get_or_create_pooled_backend(resolved)
        has_sandboxes = self._has_sandbox_manager(entry.full_capabilities)
        local_managed = self._is_local_managed_host(
            entry.full_capabilities, resolved, handle.ownership_mode
        )

        sandbox: Any = None
        sandbox_ref: Any = None
        idle_timeout_hint: int | None = None
        expires_at_raw: str | None = None

        if has_sandboxes and handle.sandbox_id:
            try:
                manager = opensol_mod.AsyncSandboxManager(entry.backend)
                sandbox_ref = opensol_mod.SandboxRef(handle.backend_type, handle.sandbox_id)
                sandbox = manager.get(sandbox_ref)
                info = await sandbox.inspect()
            except Exception as exc:
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="acquire.inspect",
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                    ownership_mode=handle.ownership_mode,
                ) from exc

            state = str(getattr(info, "state", ""))
            raw_idle = getattr(info, "idle_timeout_seconds", None)
            if isinstance(raw_idle, int) and raw_idle > 0:
                idle_timeout_hint = raw_idle
            raw_exp = getattr(info, "expires_at", None)
            if isinstance(raw_exp, str) and raw_exp.strip():
                expires_at_raw = raw_exp.strip()

            if state in _TERMINAL_LOST_STATES:
                if handle.ownership_mode == "attached":
                    raise MachineUnavailableError(
                        f"Attached machine '{handle.machine_id}' is in state '{state}'",
                        details={"machine_id": handle.machine_id, "state": state},
                    )
                raise MachineLostError(
                    f"Managed machine '{handle.machine_id}' is in terminal state '{state}'",
                    details={"machine_id": handle.machine_id, "state": state},
                )

            if state != "running":
                if handle.ownership_mode == "attached":
                    raise MachineUnavailableError(
                        f"Attached machine '{handle.machine_id}' is not running (state='{state}')",
                        details={"machine_id": handle.machine_id, "state": state},
                    )
                if state == "stopped":
                    await self._start_with_conflict_retry(
                        sandbox,
                        opensol_mod,
                        backend_type=handle.backend_type,
                        machine_id=handle.machine_id,
                        ownership_mode=handle.ownership_mode,
                    )
                # Poll until running; if a "pending" sandbox settles to "stopped" (e.g. concurrent
                # stop_idle), start it cleanly instead of hanging until readiness timeout.
                info = await self._poll_sandbox_running(
                    sandbox,
                    opensol_mod,
                    timeout_seconds=resolved.readiness_timeout_seconds,
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                    ownership_mode=handle.ownership_mode,
                    compensate_delete=False,
                    start_if_stopped=(state != "stopped"),
                )
                raw_idle = getattr(info, "idle_timeout_seconds", None)
                if isinstance(raw_idle, int) and raw_idle > 0:
                    idle_timeout_hint = raw_idle
                raw_exp = getattr(info, "expires_at", None)
                if isinstance(raw_exp, str) and raw_exp.strip():
                    expires_at_raw = raw_exp.strip()
        elif local_managed:
            await self._ensure_local_workspace_exists(handle)

        connection: Any = None
        with contextlib.suppress(MachineUnsupportedError):
            connection = self._open_connection(
                opensol_mod,
                entry,
                sandbox_ref,
                machine_id=handle.machine_id,
                ownership_mode=handle.ownership_mode,
            )

        if (
            handle.ownership_mode == "attached"
            and not has_sandboxes
            and connection is None
            and resolved.daemon_dial.mode == "none"
        ):
            raise MachineUnavailableError(
                f"Attached machine '{handle.machine_id}' ({handle.backend_type}) has neither "
                "a usable Connection nor a configured daemon dial mode",
                details={"machine_id": handle.machine_id, "backend_type": handle.backend_type},
            )

        process_manager: Any = None
        with contextlib.suppress(MachineUnsupportedError):
            process_manager = self._open_process_manager(
                opensol_mod,
                entry,
                sandbox_ref,
                connection,
                machine_id=handle.machine_id,
                ownership_mode=handle.ownership_mode,
            )

        resolved_fp = _boot_profile_fingerprint(resolved)
        cached_dc = self._daemon_caps_by_machine.get(handle.machine_id)
        daemon_caps_obj = (
            cached_dc[0] if cached_dc is not None and cached_dc[2] == resolved_fp else None
        )
        caps = project_machine_capabilities(
            entry.full_capabilities,
            profile=resolved,
            ownership_mode=handle.ownership_mode,
            connection_caps_override=entry.connection_caps,
            process_manager_caps_override=entry.pm_caps,
            daemon_caps=daemon_caps_obj.to_dict() if daemon_caps_obj is not None else None,
            local_workspace_managed=local_managed,
        )

        self._active_leases_by_machine[handle.machine_id] = (
            self._active_leases_by_machine.get(handle.machine_id, 0) + 1
        )

        keepalive_task: asyncio.Task[None] | None = None
        if enable_keepalive and handle.ownership_mode == "managed":
            if sandbox is not None and caps.supports_native_set_timeout:
                ttl = idle_timeout_hint or caps.default_idle_sleep_seconds or 300
                interval = keepalive_interval_seconds or min(
                    self._default_lease_keepalive_interval, max(1.0, ttl / 2.0)
                )
                initial_remaining = _parse_rfc3339_remaining_seconds(expires_at_raw)
                keepalive_task = asyncio.create_task(
                    self._lease_keepalive_loop(
                        sandbox,
                        machine_id=handle.machine_id,
                        ttl_seconds=ttl,
                        interval=interval,
                        initial_remaining_seconds=initial_remaining,
                    ),
                    name=f"kaly-lease-keepalive-{handle.machine_id}",
                )
            elif caps.sleep_behavior == "ephemeral" and self._on_lease_heartbeat is not None:
                ephemeral_ttl = caps.default_idle_sleep_seconds or 900
                interval = keepalive_interval_seconds or min(
                    self._default_lease_keepalive_interval, max(1.0, ephemeral_ttl / 3.0)
                )
                keepalive_task = asyncio.create_task(
                    self._ephemeral_lease_heartbeat_loop(
                        machine_id=handle.machine_id,
                        interval=interval,
                    ),
                    name=f"kaly-lease-ephemeral-{handle.machine_id}",
                )

        released = False

        async def _release_lease() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                if keepalive_task is not None and not keepalive_task.done():
                    keepalive_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await keepalive_task
            finally:
                remaining = self._active_leases_by_machine.get(handle.machine_id, 0) - 1
                if remaining <= 0:
                    self._active_leases_by_machine.pop(handle.machine_id, None)
                else:
                    self._active_leases_by_machine[handle.machine_id] = remaining

        return MachineLease(
            handle=handle,
            profile=resolved,
            capabilities=caps,
            opensol_backend=entry.backend,
            sandbox=sandbox,
            connection=connection,
            process_manager=process_manager,
            on_release=_release_lease,
        )

    async def _start_with_conflict_retry(
        self,
        sandbox: Any,
        opensol_mod: Any,
        *,
        backend_type: str,
        machine_id: str,
        ownership_mode: MachineOwnershipMode,
    ) -> None:
        """Start a stopped sandbox, retrying once on ``ConflictError`` (Idle Stopper race)."""
        for attempt in range(2):
            try:
                await sandbox.start()
                return
            except Exception as exc:
                if attempt == 0 and match_error_class(exc, opensol_mod, "ConflictError"):
                    try:
                        recheck = await sandbox.inspect()
                    except Exception as recheck_exc:
                        raise self._map_opensol_error(
                            recheck_exc,
                            opensol_mod,
                            operation="acquire.start_recheck",
                            backend_type=backend_type,
                            machine_id=machine_id,
                            ownership_mode=ownership_mode,
                        ) from recheck_exc
                    recheck_state = str(getattr(recheck, "state", ""))
                    if recheck_state != "stopped":
                        return
                    await asyncio.sleep(self._readiness_poll_interval)
                    continue
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="acquire.start",
                    backend_type=backend_type,
                    machine_id=machine_id,
                    ownership_mode=ownership_mode,
                ) from exc

    async def _lease_keepalive_loop(
        self,
        sandbox: Any,
        *,
        machine_id: str,
        ttl_seconds: int,
        interval: float,
        initial_remaining_seconds: float | None = None,
    ) -> None:
        remaining = initial_remaining_seconds
        refresh_threshold = max(interval, min(60.0, float(ttl_seconds) / 2.0))
        while True:
            # If expires_at is already within the early-refresh safety margin, refresh immediately.
            if remaining is not None and remaining <= refresh_threshold:
                try:
                    await sandbox.set_timeout(float(ttl_seconds))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("Immediate in-lease sandbox.set_timeout failed", exc_info=True)
                if self._on_lease_heartbeat is not None:
                    with contextlib.suppress(Exception):
                        await self._on_lease_heartbeat(machine_id)
                remaining = float(ttl_seconds)

            await asyncio.sleep(interval)

            # Re-inspect O5 expires_at so we never shorten an active longer keep_awake lease.
            current_remaining: float | None = None
            try:
                info = await sandbox.inspect()
                current_remaining = _parse_rfc3339_remaining_seconds(
                    getattr(info, "expires_at", None)
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                current_remaining = (remaining - interval) if remaining is not None else None

            if current_remaining is not None and current_remaining > float(ttl_seconds):
                # Longer external keep_awake window is active; preserve it without shortening.
                remaining = current_remaining
            else:
                target_ttl = float(
                    max(
                        ttl_seconds,
                        math.ceil(current_remaining) if current_remaining is not None else 0,
                    )
                )
                try:
                    await sandbox.set_timeout(target_ttl)
                    remaining = target_ttl
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("In-lease sandbox.set_timeout heartbeat failed", exc_info=True)

            if self._on_lease_heartbeat is not None:
                with contextlib.suppress(Exception):
                    await self._on_lease_heartbeat(machine_id)

    async def _ephemeral_lease_heartbeat_loop(
        self,
        *,
        machine_id: str,
        interval: float,
    ) -> None:
        while True:
            if self._on_lease_heartbeat is not None:
                try:
                    await self._on_lease_heartbeat(machine_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("Ephemeral lease heartbeat callback failed", exc_info=True)
            await asyncio.sleep(interval)

    # ------------------------------------------------------------------
    # Lifecycle: create / inspect / exec / keep_alive / stop_idle / destroy / detach
    # ------------------------------------------------------------------

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        """Create a ``managed`` Machine or bind an ``attached`` Machine."""
        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(
            spec.backend_type,
            explicit=spec.profile,
            ownership_mode=spec.ownership_mode,
        )
        eff_ownership: MachineOwnershipMode = spec.ownership_mode

        if spec.resolved_snapshot_ref:
            if eff_ownership == "attached":
                raise MachineUnsupportedError(
                    "Attached machines cannot be derived from a machine or snapshot source"
                )
            if not spec.resolved_snapshot_ref.startswith("artifact://"):
                raise MachineUnsupportedError(
                    f"Unsupported non-artifact snapshot reference '{spec.resolved_snapshot_ref}' "
                    f"on backend '{spec.backend_type}'",
                    details={
                        "backend_type": spec.backend_type,
                        "snapshot_ref": spec.resolved_snapshot_ref,
                    },
                )
            if (
                spec.resolved_snapshot_backend
                and spec.resolved_snapshot_backend != spec.backend_type
            ):
                raise MachineUnsupportedError(
                    f"Cannot restore snapshot created on backend "
                    f"'{spec.resolved_snapshot_backend}' onto '{spec.backend_type}'",
                    details={
                        "source_backend_type": spec.resolved_snapshot_backend,
                        "target_backend_type": spec.backend_type,
                    },
                )

        self.bind_machine_profile(
            spec.machine_id,
            resolved,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
        )
        try:
            return await self._create_bound(opensol_mod, resolved, spec, eff_ownership)
        except BaseException:
            self._profiles_by_machine.pop(spec.machine_id, None)
            self._machine_scope.pop(spec.machine_id, None)
            self._evict_orphaned_pool_entry(resolved)
            raise

    async def _create_bound(
        self,
        opensol_mod: Any,
        resolved: MachineBackendProfile,
        spec: MachineCreateSpec,
        eff_ownership: MachineOwnershipMode,
    ) -> MachineHandle:
        entry = self._get_or_create_pooled_backend(resolved)
        has_sandboxes = self._has_sandbox_manager(entry.full_capabilities)
        local_managed = self._is_local_managed_host(
            entry.full_capabilities, resolved, eff_ownership
        )

        # Attached external host: validate config & reachability, never create physical sandbox.
        if eff_ownership == "attached":
            if spec.source is not None:
                raise MachineUnsupportedError(
                    "Attached machines cannot be derived from a machine or snapshot source"
                )
            endpoint_val = (
                resolved.opensol_config.get("destination")
                or resolved.opensol_config.get("endpoint")
                or resolved.opensol_config.get("base_url")
                or resolved.daemon_dial.endpoint_template
            )
            sandbox_id = (
                str(spec.sandbox_spec["sandbox_id"])
                if spec.sandbox_spec.get("sandbox_id")
                else (
                    str(resolved.default_sandbox_spec["sandbox_id"])
                    if resolved.default_sandbox_spec.get("sandbox_id")
                    else None
                )
            )
            if has_sandboxes:
                if not sandbox_id:
                    raise MachineConfigError(
                        f"Attached sandbox backend '{spec.backend_type}' requires "
                        "sandbox_spec.sandbox_id"
                    )
                try:
                    manager = opensol_mod.AsyncSandboxManager(entry.backend)
                    sb_ref = opensol_mod.SandboxRef(spec.backend_type, sandbox_id)
                    info = await manager.get(sb_ref).inspect()
                except Exception as exc:
                    raise self._map_opensol_error(
                        exc,
                        opensol_mod,
                        operation="attach.inspect",
                        backend_type=spec.backend_type,
                        machine_id=spec.machine_id,
                        ownership_mode="attached",
                    ) from exc
                sb_state = str(getattr(info, "state", ""))
                if sb_state != "running":
                    raise MachineUnavailableError(
                        f"Attached machine '{spec.machine_id}' sandbox '{sandbox_id}' is not "
                        f"running (state='{sb_state}')",
                        details={"machine_id": spec.machine_id, "state": sb_state},
                    )
            else:
                conn_probe: Any = None
                with contextlib.suppress(MachineUnsupportedError):
                    conn_probe = self._open_connection(
                        opensol_mod,
                        entry,
                        None,
                        machine_id=spec.machine_id,
                        ownership_mode="attached",
                    )
                if conn_probe is not None:
                    try:
                        probe_res = await conn_probe.exec(["true"], timeout=10.0)
                    except Exception as exc:
                        raise self._map_opensol_error(
                            exc,
                            opensol_mod,
                            operation="attach.probe",
                            backend_type=spec.backend_type,
                            machine_id=spec.machine_id,
                            ownership_mode="attached",
                        ) from exc
                    if getattr(probe_res, "exit_code", None) != 0:
                        raise MachineUnavailableError(
                            f"Attached machine '{spec.machine_id}' ({spec.backend_type}) failed "
                            "reachability probe",
                            details={
                                "machine_id": spec.machine_id,
                                "exit_code": getattr(probe_res, "exit_code", None),
                            },
                        )

            caps = project_machine_capabilities(
                entry.full_capabilities,
                profile=resolved,
                ownership_mode="attached",
                connection_caps_override=entry.connection_caps,
                process_manager_caps_override=entry.pm_caps,
                local_workspace_managed=False,
            )
            return MachineHandle(
                machine_id=spec.machine_id,
                backend_type=spec.backend_type,
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                ownership_mode="attached",
                profile_id=resolved.profile_id,
                sandbox_id=sandbox_id,
                connection_endpoint=str(endpoint_val) if endpoint_val else None,
                capabilities=caps,
            )

        # Managed local directory workspace (no Layer-1 sandboxes in OpenSOL).
        if not has_sandboxes:
            if not local_managed:
                raise MachineConfigError(
                    f"Backend '{spec.backend_type}' does not support Layer-1 sandbox creation; "
                    "use ownership_mode='attached' to connect to an existing host",
                    details={"backend_type": spec.backend_type, "ownership_mode": eff_ownership},
                )
            layout = await anyio.to_thread.run_sync(
                create_local_layout_sync,
                resolved.local_root or self._default_local_root,
                resolved.daemon_dial.oar_sessions_root or self._default_oar_sessions_root,
                spec.namespace,
                spec.machine_id,
            )
            caps = project_machine_capabilities(
                entry.full_capabilities,
                profile=resolved,
                ownership_mode="managed",
                connection_caps_override=entry.connection_caps,
                process_manager_caps_override=entry.pm_caps,
                local_workspace_managed=True,
            )
            handle = MachineHandle(
                machine_id=spec.machine_id,
                backend_type=spec.backend_type,
                namespace=spec.namespace,
                resource_group_id=spec.resource_group_id,
                ownership_mode="managed",
                profile_id=resolved.profile_id,
                local_layout=layout,
                capabilities=caps,
            )
            if spec.resolved_snapshot_ref:
                try:
                    await self._restore_snapshot_into_handle(
                        handle,
                        snapshot_ref=spec.resolved_snapshot_ref,
                        namespace=spec.namespace,
                        profile=resolved,
                        snapshot_fidelity=spec.resolved_snapshot_fidelity,
                    )
                except BaseException:
                    await self.destroy(handle)
                    raise
            return handle

        # Managed Layer-1 OpenSOL Sandbox creation via polymorphic SandboxSpec.from_dict.
        merged_spec = _merge_sandbox_spec(resolved, spec)
        try:
            sb_spec = opensol_mod.SandboxSpec.from_dict(
                {"backend": spec.backend_type, "spec": merged_spec}
            )
        except Exception as exc:
            raise MachineConfigError(
                f"Failed to construct OpenSOL SandboxSpec for '{spec.backend_type}': {exc}",
                details={"machine_id": spec.machine_id, "backend_type": spec.backend_type},
            ) from exc

        try:
            manager = opensol_mod.AsyncSandboxManager(entry.backend)
            sandbox = await manager.create(sb_spec)
        except Exception as exc:
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="create",
                backend_type=spec.backend_type,
                machine_id=spec.machine_id,
                ownership_mode="managed",
            ) from exc

        await self._ensure_sandbox_started_and_running(
            sandbox,
            opensol_mod,
            timeout_seconds=resolved.readiness_timeout_seconds,
            backend_type=spec.backend_type,
            machine_id=spec.machine_id,
            ownership_mode="managed",
            compensate_delete=True,
        )

        ref_obj = sandbox.ref
        sandbox_id = str(getattr(ref_obj, "id", ""))
        if not sandbox_id:
            await self._compensate_delete(sandbox, machine_id=spec.machine_id, reason="empty_ref")
            raise MachineUnavailableError(
                f"OpenSOL create() for '{spec.backend_type}' returned empty SandboxRef.id"
            )

        caps = project_machine_capabilities(
            entry.full_capabilities,
            profile=resolved,
            ownership_mode="managed",
            connection_caps_override=entry.connection_caps,
            process_manager_caps_override=entry.pm_caps,
            local_workspace_managed=False,
        )
        handle = MachineHandle(
            machine_id=spec.machine_id,
            backend_type=spec.backend_type,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            ownership_mode="managed",
            profile_id=resolved.profile_id,
            sandbox_id=sandbox_id,
            capabilities=caps,
        )

        if spec.resolved_snapshot_ref:
            try:
                await self._restore_snapshot_into_handle(
                    handle,
                    snapshot_ref=spec.resolved_snapshot_ref,
                    namespace=spec.namespace,
                    profile=resolved,
                    snapshot_fidelity=spec.resolved_snapshot_fidelity,
                )
            except BaseException:
                await self.destroy(handle)
                raise

        return handle

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        """Query factual backend-reported runtime state for ``handle``."""
        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(
            handle.backend_type,
            machine_id=handle.machine_id,
            profile_id=handle.profile_id,
            ownership_mode=handle.ownership_mode,
        )
        entry = self._get_or_create_pooled_backend(resolved)
        has_sandboxes = self._has_sandbox_manager(entry.full_capabilities)
        local_managed = self._is_local_managed_host(
            entry.full_capabilities, resolved, handle.ownership_mode
        )

        if has_sandboxes and handle.sandbox_id:
            try:
                manager = opensol_mod.AsyncSandboxManager(entry.backend)
                ref = opensol_mod.SandboxRef(handle.backend_type, handle.sandbox_id)
                info = await manager.get(ref).inspect()
            except Exception as exc:
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="inspect",
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                    ownership_mode=handle.ownership_mode,
                ) from exc

            state = str(getattr(info, "state", "unknown"))
            if state in _TERMINAL_LOST_STATES:
                if handle.ownership_mode == "attached":
                    raise MachineUnavailableError(
                        f"Attached machine '{handle.machine_id}' entered state '{state}'",
                        details={"machine_id": handle.machine_id, "state": state},
                    )
                raise MachineLostError(
                    f"Managed machine '{handle.machine_id}' entered terminal state '{state}'",
                    details={"machine_id": handle.machine_id, "state": state},
                )
            meta: dict[str, Any] = {
                "sandbox_id": handle.sandbox_id,
                "native_state": getattr(info, "native_state", None),
                "labels": dict(getattr(info, "labels", None) or {}),
            }
            if getattr(info, "expires_at", None) is not None:
                meta["expires_at"] = info.expires_at
            if getattr(info, "idle_timeout_seconds", None) is not None:
                meta["idle_timeout_seconds"] = info.idle_timeout_seconds
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type=handle.backend_type,
                state=state,
                metadata=meta,
            )

        if local_managed:
            layout = await self._ensure_local_workspace_exists(handle)
            return MachineInspectResult(
                machine_id=handle.machine_id,
                backend_type=handle.backend_type,
                state="running",
                metadata={"workspace_dir": layout["workspace_dir"]},
            )

        # Attached connection-only host: probe via lightweight `true` exec directly so
        # opensol.NotFoundError maps to 503 MachineUnavailableError (matching _create_bound).
        async with await self.acquire(handle, enable_keepalive=False) as lease:
            if lease.connection is None:
                raise MachineUnavailableError(
                    f"Attached machine '{handle.machine_id}' ({handle.backend_type}) "
                    "has no exec Connection for reachability probe",
                    details={"machine_id": handle.machine_id, "backend_type": handle.backend_type},
                )
            try:
                probe_res = await lease.connection.exec(["true"], timeout=10.0)
            except Exception as exc:
                raise self._map_opensol_error(
                    exc,
                    opensol_mod,
                    operation="inspect.probe",
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                    ownership_mode="attached",
                ) from exc
        if getattr(probe_res, "exit_code", None) != 0:
            raise MachineUnavailableError(
                f"Attached machine '{handle.machine_id}' failed reachability probe",
                details={
                    "machine_id": handle.machine_id,
                    "exit_code": getattr(probe_res, "exit_code", None),
                },
            )
        return MachineInspectResult(
            machine_id=handle.machine_id,
            backend_type=handle.backend_type,
            state="running",
            metadata={"connection_endpoint": handle.connection_endpoint},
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
        """Execute ``command`` via OpenSOL Layer-2 ``Connection`` with O4 ``max_output_bytes``."""
        if max_output_bytes < 1:
            raise MachineConfigError("max_output_bytes must be >= 1")
        opensol_mod = self._require_opensol()
        is_shell, normalized = normalize_command(command, shell=shell)

        async with await self.acquire(handle, enable_keepalive=True) as lease:
            if lease.connection is None:
                raise MachineUnsupportedError(
                    f"Machine '{handle.machine_id}' ({handle.backend_type}) has no exec Connection"
                )
            effective_cwd = cwd
            effective_env: dict[str, str] | None = dict(env) if env is not None else None
            if handle.local_layout:
                if effective_cwd is None:
                    effective_cwd = handle.local_layout["workspace_dir"]
                local_env = {
                    k: os.environ[k] for k in _SAFE_LOCAL_ENV_VARS if k in os.environ
                }
                local_env["HOME"] = handle.local_layout["home_dir"]
                local_env["KALY_WORKSPACE"] = handle.local_layout["workspace_dir"]
                if effective_env:
                    local_env.update(effective_env)
                effective_env = local_env

            try:
                if is_shell:
                    assert isinstance(normalized, str)
                    raw = await lease.connection.shell(
                        normalized,
                        cwd=effective_cwd,
                        env=effective_env,
                        stdin=stdin,
                        timeout=timeout_seconds,
                        max_output_bytes=max_output_bytes,
                    )
                else:
                    assert isinstance(normalized, list)
                    raw = await lease.connection.exec(
                        normalized,
                        cwd=effective_cwd,
                        env=effective_env,
                        stdin=stdin,
                        timeout=timeout_seconds,
                        max_output_bytes=max_output_bytes,
                    )
            except Exception as exc:
                if timeout_seconds is not None and match_error_class(
                    exc, opensol_mod, "TimeoutError"
                ):
                    return ExecResult(
                        exit_code=-1,
                        stdout=b"",
                        stderr=str(exc).encode("utf-8", errors="replace")[:max_output_bytes],
                        timed_out=True,
                        truncated=False,
                    )
                mapped = await self._map_ambiguous_not_found(
                    exc,
                    opensol_mod,
                    handle=handle,
                    sandbox=lease.sandbox,
                    operation="exec",
                )
                raise mapped from exc

        stdout_raw = bytes(getattr(raw, "stdout", b""))
        stderr_raw = bytes(getattr(raw, "stderr", b""))
        truncated = bool(getattr(raw, "truncated", False))
        if len(stdout_raw) > max_output_bytes:
            stdout_raw = stdout_raw[:max_output_bytes]
            truncated = True
        if len(stderr_raw) > max_output_bytes:
            stderr_raw = stderr_raw[:max_output_bytes]
            truncated = True
        raw_exit_code = getattr(raw, "exit_code", None)
        if raw_exit_code is not None:
            exit_code = int(raw_exit_code)
        else:
            raw_sig = getattr(raw, "signal", None)
            exit_code = -raw_sig if isinstance(raw_sig, int) and raw_sig > 0 else -1
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_raw,
            stderr=stderr_raw,
            timed_out=False,
            truncated=truncated,
        )

    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Layer-1 keep-awake: O1 ``set_timeout`` when supported, else reachability check."""
        if handle.ownership_mode == "attached":
            await self.inspect(handle)
            return

        opensol_mod = self._require_opensol()
        async with await self.acquire(handle, enable_keepalive=False) as lease:
            if lease.sandbox is not None and lease.capabilities.supports_native_set_timeout:
                effective_ttl = (
                    ttl_seconds
                    if ttl_seconds is not None and ttl_seconds > 0
                    else (lease.capabilities.default_idle_sleep_seconds or 300)
                )
                try:
                    await lease.sandbox.set_timeout(float(effective_ttl))
                except Exception as exc:
                    raise self._map_opensol_error(
                        exc,
                        opensol_mod,
                        operation="set_timeout",
                        backend_type=handle.backend_type,
                        machine_id=handle.machine_id,
                        ownership_mode=handle.ownership_mode,
                    ) from exc

    async def stop_idle_status(self, handle: MachineHandle) -> StopIdleStatus:
        """Stop an idle ``managed`` ephemeral sandbox, returning an explicit outcome status."""
        if handle.ownership_mode != "managed":
            return "unsupported"
        if self.has_active_lease(handle.machine_id):
            return "busy"
        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(
            handle.backend_type,
            machine_id=handle.machine_id,
            profile_id=handle.profile_id,
            ownership_mode="managed",
        )
        entry = self._get_or_create_pooled_backend(resolved)
        if not self._has_sandbox_manager(entry.full_capabilities) or not handle.sandbox_id:
            return "unsupported"
        caps = project_machine_capabilities(
            entry.full_capabilities,
            profile=resolved,
            ownership_mode="managed",
        )
        if caps.sleep_behavior != "ephemeral":
            return "unsupported"
        try:
            manager = opensol_mod.AsyncSandboxManager(entry.backend)
            sandbox = manager.get(opensol_mod.SandboxRef(handle.backend_type, handle.sandbox_id))
            info = await sandbox.inspect()
            state = str(getattr(info, "state", ""))
            if state in _TERMINAL_LOST_STATES:
                raise MachineLostError(
                    f"Managed machine '{handle.machine_id}' entered terminal state '{state}'"
                )
            if state == "stopped":
                return "already_stopped"
            if state != "running":
                return "pending"
            await sandbox.stop()
            return "stopped"
        except MachineError:
            raise
        except Exception as exc:
            raise self._map_opensol_error(
                exc,
                opensol_mod,
                operation="stop_idle",
                backend_type=handle.backend_type,
                machine_id=handle.machine_id,
                ownership_mode="managed",
            ) from exc

    async def stop_idle(self, handle: MachineHandle) -> bool:
        """Stop an idle ``managed`` ephemeral sandbox via OpenSOL ``sandbox.stop()``."""
        return (await self.stop_idle_status(handle)) == "stopped"

    def _clear_machine_runtime_state(self, machine_id: str) -> None:
        self._profiles_by_machine.pop(machine_id, None)
        self._machine_scope.pop(machine_id, None)
        self._daemon_caps_by_machine.pop(machine_id, None)
        for key in [k for k in self._process_pty_by_key if k[0] == machine_id]:
            self._process_pty_by_key.pop(key, None)
        for key in [k for k in self._process_pty_mut_gen_by_key if k[0] == machine_id]:
            self._process_pty_mut_gen_by_key.pop(key, None)

    async def detach(self, handle: MachineHandle) -> None:
        """Detach an ``attached`` Machine without destroying the external physical host."""
        bound = self._profiles_by_machine.get(handle.machine_id)
        await self._stop_managed_daemon(handle.machine_id)
        self._clear_machine_runtime_state(handle.machine_id)
        if bound is not None:
            self._evict_orphaned_pool_entry(bound)

    async def destroy(self, handle: MachineHandle) -> None:
        """Idempotently destroy a ``managed`` physical Machine (never destroys ``attached``)."""
        if handle.ownership_mode == "attached":
            await self.detach(handle)
            return

        bound = self._profiles_by_machine.get(handle.machine_id)
        await self._stop_managed_daemon(handle.machine_id)
        if handle.local_layout:
            await anyio.to_thread.run_sync(remove_local_dirs_sync, handle.local_layout)
            self._clear_machine_runtime_state(handle.machine_id)
            if bound is not None:
                self._evict_orphaned_pool_entry(bound)
            return

        resolved_for_cleanup: MachineBackendProfile | None = None
        if handle.sandbox_id:
            opensol_mod = self._require_opensol()
            resolved = self._resolve_profile(
                handle.backend_type,
                machine_id=handle.machine_id,
                profile_id=handle.profile_id,
                ownership_mode="managed",
            )
            resolved_for_cleanup = resolved
            entry = self._get_or_create_pooled_backend(resolved)
            if self._has_sandbox_manager(entry.full_capabilities):
                manager = opensol_mod.AsyncSandboxManager(entry.backend)
                sandbox = manager.get(
                    opensol_mod.SandboxRef(handle.backend_type, handle.sandbox_id)
                )
                try:
                    await sandbox.delete()
                except Exception as exc:
                    if match_error_class(exc, opensol_mod, "NotFoundError"):
                        self._clear_machine_runtime_state(handle.machine_id)
                        self._evict_orphaned_pool_entry(resolved)
                        return
                    raise self._map_opensol_error(
                        exc,
                        opensol_mod,
                        operation="destroy",
                        backend_type=handle.backend_type,
                        machine_id=handle.machine_id,
                        ownership_mode="managed",
                    ) from exc
                await self._confirm_sandbox_deleted(
                    sandbox,
                    opensol_mod,
                    timeout_seconds=min(resolved.readiness_timeout_seconds, 15.0),
                    backend_type=handle.backend_type,
                    machine_id=handle.machine_id,
                )

        # Pop machine credentials/state ONLY after physical deletion is confirmed so transient
        # errors preserve credentials for Stage-2/3 GC retries, then evict any orphaned pool entry.
        self._clear_machine_runtime_state(handle.machine_id)
        cleanup_profile = resolved_for_cleanup or bound
        if cleanup_profile is not None:
            self._evict_orphaned_pool_entry(cleanup_profile)

    async def _confirm_sandbox_deleted(
        self,
        sandbox: Any,
        opensol_mod: Any,
        *,
        timeout_seconds: float,
        backend_type: str,
        machine_id: str,
    ) -> None:
        """Poll ``sandbox.inspect()`` after ``delete()`` until ``NotFoundError``."""
        try:
            async with asyncio.timeout(max(0.5, timeout_seconds)):
                while True:
                    try:
                        await sandbox.inspect()
                    except Exception as exc:
                        if match_error_class(exc, opensol_mod, "NotFoundError"):
                            return
                        raise self._map_opensol_error(
                            exc,
                            opensol_mod,
                            operation="destroy.confirm",
                            backend_type=backend_type,
                            machine_id=machine_id,
                            ownership_mode="managed",
                        ) from exc
                    await asyncio.sleep(self._readiness_poll_interval)
        except TimeoutError as exc:
            raise MachineUnavailableError(
                f"Timed out confirming deletion of sandbox for machine '{machine_id}'",
                details={"machine_id": machine_id, "backend_type": backend_type},
            ) from exc

    # ------------------------------------------------------------------
    # Tier-2 Guest Daemon Dialing (Capability-Driven, Zero Landlock)
    # ------------------------------------------------------------------

    async def get_control_endpoint(
        self,
        handle: MachineHandle,
        *,
        dial_mode: DaemonDialMode | None = None,
        profile: MachineBackendProfile | None = None,
    ) -> ControlEndpoint:
        """Resolve (or lazily bootstrap) the Tier-2 Go daemon Forward Control Plane endpoint."""
        resolved = self._resolve_profile(
            handle.backend_type,
            machine_id=handle.machine_id,
            profile_id=handle.profile_id,
            explicit=profile,
            ownership_mode=handle.ownership_mode,
        )
        dial = resolved.daemon_dial
        mode: DaemonDialMode = dial_mode if dial_mode is not None else dial.mode
        resolved_fp = _boot_profile_fingerprint(resolved)

        # Ad-hoc profile=/dial_mode= overrides must never pollute the machine's cached daemon caps
        # (internal callers passing profile=resolved matching base_resolved cache normally).
        is_override = False
        if profile is not None or dial_mode is not None:
            try:
                base_resolved = self._resolve_profile(
                    handle.backend_type,
                    machine_id=handle.machine_id,
                    profile_id=handle.profile_id,
                    explicit=None,
                    ownership_mode=handle.ownership_mode,
                )
            except MachineConfigError:
                base_resolved = None
            if base_resolved is not None and (
                resolved_fp != _boot_profile_fingerprint(base_resolved)
                or mode != base_resolved.daemon_dial.mode
            ):
                is_override = True
        persist_cache = not is_override

        if mode == "none":
            raise MachineConfigError(
                f"Machine '{handle.machine_id}' has daemon_dial.mode='none'",
                details={"machine_id": handle.machine_id, "dial_mode": "none"},
            )

        if mode == "local_uds":
            ep = await self._ensure_local_daemon(
                handle, resolved, profile_fp=resolved_fp, persist_cache=persist_cache
            )
            if persist_cache:
                self._machine_scope.setdefault(
                    handle.machine_id, (handle.namespace, handle.resource_group_id)
                )
            return ep

        token = dial.control_token
        if not token:
            raise MachineConfigError(
                f"Remote daemon dial mode '{mode}' requires daemon_dial.control_token",
                details={"machine_id": handle.machine_id, "dial_mode": mode},
            )

        if mode == "opensol_expose":
            async with await self.acquire(
                handle, enable_keepalive=False, profile=resolved
            ) as lease:
                if lease.sandbox is None or not lease.capabilities.supports_port_exposure:
                    raise MachineUnsupportedError(
                        f"Backend '{handle.backend_type}' does not support OpenSOL O2 expose_port",
                        details={
                            "machine_id": handle.machine_id,
                            "backend_type": handle.backend_type,
                        },
                    )
                opensol_mod = self._require_opensol()
                try:
                    exposed = await lease.sandbox.expose_port(dial.effective_remote_port)
                except Exception as exc:
                    raise self._map_opensol_error(
                        exc,
                        opensol_mod,
                        operation="expose_port",
                        backend_type=handle.backend_type,
                        machine_id=handle.machine_id,
                        ownership_mode=handle.ownership_mode,
                    ) from exc
            merged_headers = dict(dial.extra_headers)
            raw_exp_headers = getattr(exposed, "headers", None)
            if isinstance(raw_exp_headers, Mapping):
                merged_headers.update({str(k): str(v) for k, v in raw_exp_headers.items()})
            exposed_url = str(getattr(exposed, "url", "") or "").strip().rstrip("/")
            if not exposed_url:
                raise MachineUnavailableError(
                    f"OpenSOL expose_port returned an empty URL for machine '{handle.machine_id}'",
                    details={"machine_id": handle.machine_id, "dial_mode": "opensol_expose"},
                )
            endpoint = ControlEndpoint(
                control_url=exposed_url,
                control_token=token,
                dial_mode="opensol_expose",
                extra_headers=merged_headers,
                tls_ca=getattr(exposed, "tls_ca", None) or dial.tls_ca,
            )
            await self._probe_remote_daemon_capabilities(
                handle.machine_id, endpoint, profile_fp=resolved_fp, persist_cache=persist_cache
            )
            if persist_cache:
                self._machine_scope.setdefault(
                    handle.machine_id, (handle.namespace, handle.resource_group_id)
                )
            return endpoint

        if mode == "direct_http":
            if handle.ownership_mode == "managed":
                async with await self.acquire(
                    handle, enable_keepalive=False, profile=resolved
                ):
                    pass
            url = self._format_endpoint_template(dial, handle)
            endpoint = ControlEndpoint(
                control_url=url,
                control_token=token,
                dial_mode="direct_http",
                extra_headers=dict(dial.extra_headers),
                tls_ca=dial.tls_ca,
            )
            await self._probe_remote_daemon_capabilities(
                handle.machine_id, endpoint, profile_fp=resolved_fp, persist_cache=persist_cache
            )
            if persist_cache:
                self._machine_scope.setdefault(
                    handle.machine_id, (handle.namespace, handle.resource_group_id)
                )
            return endpoint

        if mode == "ssh_forward":
            if dial.endpoint_template:
                url = self._format_endpoint_template(dial, handle)
                endpoint = ControlEndpoint(
                    control_url=url,
                    control_token=token,
                    dial_mode="ssh_forward",
                    extra_headers=dict(dial.extra_headers),
                    tls_ca=dial.tls_ca,
                )
                await self._probe_remote_daemon_capabilities(
                    handle.machine_id, endpoint, profile_fp=resolved_fp, persist_cache=persist_cache
                )
                if persist_cache:
                    self._machine_scope.setdefault(
                        handle.machine_id, (handle.namespace, handle.resource_group_id)
                    )
                return endpoint
            ep = await self._ensure_ssh_forward(
                handle,
                resolved,
                token=token,
                profile_fp=resolved_fp,
                persist_cache=persist_cache,
            )
            if persist_cache:
                self._machine_scope.setdefault(
                    handle.machine_id, (handle.namespace, handle.resource_group_id)
                )
            return ep

        raise MachineConfigError(f"Unsupported daemon_dial.mode: {mode!r}")

    async def _probe_remote_daemon_capabilities(
        self,
        machine_id: str,
        endpoint: ControlEndpoint,
        *,
        profile_fp: str,
        persist_cache: bool = True,
    ) -> DaemonCapabilities:
        """Introspect remote guest ``GET /v1/capabilities`` (Bearer-authenticated) and cache."""
        ep_fp = endpoint_dial_fingerprint(endpoint)
        if persist_cache:
            cached = self._daemon_caps_by_machine.get(machine_id)
            if cached is not None and cached[1] == ep_fp and cached[2] == profile_fp:
                return cached[0]
        try:
            async with MachineDaemonClient(
                endpoint,
                client=self._custom_http_client,
                timeout_seconds=5.0,
            ) as client:
                caps = await client.get_capabilities()
        except Exception as exc:
            err_code = (
                exc.code if isinstance(exc, MachineUnavailableError) else "machine_unavailable"
            )
            raise MachineUnavailableError(
                f"Remote Machine daemon on {endpoint.control_url} failed /v1/capabilities "
                f"handshake: {exc}",
                code=err_code,
                details={"machine_id": machine_id, "dial_mode": endpoint.dial_mode},
            ) from exc
        if persist_cache:
            self._daemon_caps_by_machine[machine_id] = (caps, ep_fp, profile_fp)
        return caps

    async def _ensure_ssh_forward(
        self,
        handle: MachineHandle,
        profile: MachineBackendProfile,
        *,
        token: str,
        profile_fp: str,
        persist_cache: bool = True,
    ) -> ControlEndpoint:
        """Start or reuse a hardened machine-scoped ``ssh -N -L`` local forwarder."""
        return await ensure_ssh_forward(
            handle=handle,
            profile=profile,
            token=token,
            daemon_lock=self._daemon_lock,
            ssh_forward_procs=self._ssh_forward_procs,
            daemon_caps_by_machine=self._daemon_caps_by_machine,
            http_client=self._custom_http_client,
            profile_fp=profile_fp,
            persist_cache=persist_cache,
        )

    @staticmethod
    def _format_endpoint_template(dial: DaemonDialConfig, handle: MachineHandle) -> str:
        return format_endpoint_template(dial, handle)

    async def _ensure_local_daemon(
        self,
        handle: MachineHandle,
        profile: MachineBackendProfile,
        *,
        profile_fp: str,
        persist_cache: bool = True,
    ) -> ControlEndpoint:
        layout = await self._ensure_local_workspace_exists(handle)
        return await ensure_local_daemon(
            handle=handle,
            profile=profile,
            layout=layout,
            default_daemon_binary=self._default_daemon_binary,
            default_daemon_args=self._default_daemon_args,
            default_oar_sessions_root=self._default_oar_sessions_root,
            daemon_lock=self._daemon_lock,
            daemon_procs=self._daemon_procs,
            daemon_caps_by_machine=self._daemon_caps_by_machine,
            profile_fp=profile_fp,
            persist_cache=persist_cache,
        )

    async def _stop_managed_daemon(self, machine_id: str) -> None:
        async with self._daemon_lock:
            managed = self._daemon_procs.pop(machine_id, None)
            ssh_fwd = self._ssh_forward_procs.pop(machine_id, None)
        if managed is not None:
            await terminate_process_group(managed.proc)
        if ssh_fwd is not None:
            await terminate_process_group(ssh_fwd.proc, stderr_task=ssh_fwd.stderr_task)

    # ------------------------------------------------------------------
    # Unified Derivation: Live Fork & Pure Logical Snapshot (Overlay §4)
    # ------------------------------------------------------------------

    def _resolve_derivation_fidelity(
        self,
        *,
        requested: RequestedForkFidelity,
        can_memory_and_fs: bool,
        can_filesystem_only: bool,
        operation: str,
        machine_id: str,
        backend_type: str,
    ) -> ForkFidelity:
        if requested == "auto":
            if can_memory_and_fs:
                return "memory_and_fs"
            if can_filesystem_only:
                return "filesystem_only"
            raise MachineUnsupportedError(
                f"{operation} is not supported on machine '{machine_id}' ({backend_type})",
                details={
                    "machine_id": machine_id,
                    "backend_type": backend_type,
                    "requested_fidelity": requested,
                },
            )
        if requested == "memory_and_fs":
            if can_memory_and_fs:
                return "memory_and_fs"
            raise MachineUnsupportedError(
                f"{operation}(memory_and_fs) is not supported on machine '{machine_id}' "
                f"({backend_type})",
                details={
                    "machine_id": machine_id,
                    "backend_type": backend_type,
                    "requested_fidelity": requested,
                },
            )
        if requested == "filesystem_only":
            if can_filesystem_only:
                return "filesystem_only"
            raise MachineUnsupportedError(
                f"{operation}(filesystem_only) is not supported on machine '{machine_id}' "
                f"({backend_type})",
                details={
                    "machine_id": machine_id,
                    "backend_type": backend_type,
                    "requested_fidelity": requested,
                },
            )
        raise MachineConfigError(f"Invalid requested fidelity: {requested!r}")

    async def _assert_daemon_idle_for_full_state_derivation(
        self,
        handle: MachineHandle,
        profile: MachineBackendProfile,
    ) -> None:
        """Fail closed with ``409 machine_busy`` if active tunnels or OAR sessions exist."""
        if profile.daemon_dial.mode == "none":
            return
        endpoint = await self.get_control_endpoint(handle, profile=profile)
        async with MachineDaemonClient(endpoint, client=self._custom_http_client) as client:
            state = await client.get_state()
        if state.is_busy:
            raise MachineBusyError(
                f"Machine '{handle.machine_id}' has active tunnels ({state.active_tunnels}) or "
                f"OAR sessions ({state.active_oar_sessions}); cannot execute memory_and_fs "
                "derivation while busy",
                details={
                    "machine_id": handle.machine_id,
                    "active_tunnels": state.active_tunnels,
                    "active_oar_sessions": state.active_oar_sessions,
                },
            )

    async def _reset_child_ephemeral_state(
        self,
        child_handle: MachineHandle,
        profile: MachineBackendProfile,
    ) -> None:
        """Call ``POST /v1/reset-ephemeral`` on a derived child daemon."""
        if profile.daemon_dial.mode == "none":
            return
        endpoint = await self.get_control_endpoint(child_handle, profile=profile)
        async with MachineDaemonClient(endpoint, client=self._custom_http_client) as client:
            await client.reset_ephemeral(purge_oar_session_dirs=True)

    async def fork_machine(
        self,
        source_handle: MachineHandle,
        *,
        target_machine_id: str,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: RequestedForkFidelity = "auto",
        profile: MachineBackendProfile | None = None,
    ) -> ForkResult:
        """Live-fork ``source_handle`` into a new mutable ``MachineHandle``."""
        if source_handle.ownership_mode == "attached":
            raise MachineUnsupportedError(
                f"Attached machine '{source_handle.machine_id}' does not support fork",
                details={"machine_id": source_handle.machine_id, "ownership_mode": "attached"},
            )

        opensol_mod = self._require_opensol()
        resolved = self._resolve_profile(
            source_handle.backend_type,
            machine_id=source_handle.machine_id,
            profile_id=source_handle.profile_id,
            explicit=profile,
            ownership_mode="managed",
        )
        try:
            return await self._fork_machine_with_profile(
                opensol_mod,
                source_handle,
                resolved=resolved,
                target_machine_id=target_machine_id,
                target_resource_group_id=target_resource_group_id,
                target_namespace=target_namespace,
                fidelity=fidelity,
            )
        except BaseException:
            self._evict_orphaned_pool_entry(resolved)
            raise

    async def _fork_machine_with_profile(
        self,
        opensol_mod: Any,
        source_handle: MachineHandle,
        *,
        resolved: MachineBackendProfile,
        target_machine_id: str,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: RequestedForkFidelity,
    ) -> ForkResult:
        entry = self._get_or_create_pooled_backend(resolved)
        local_managed = self._is_local_managed_host(
            entry.full_capabilities, resolved, "managed"
        )
        fork_caps, transfer_caps = _extract_fork_and_transfer_caps(entry)

        can_mem = bool(fork_caps and fork_caps.get("preserves_memory", False))
        can_fs = bool(
            (fork_caps and not fork_caps.get("preserves_memory", False))
            or (transfer_caps and transfer_caps.get("archive", False))
            or local_managed
        )
        actual_fidelity = self._resolve_derivation_fidelity(
            requested=fidelity,
            can_memory_and_fs=can_mem,
            can_filesystem_only=can_fs,
            operation="fork",
            machine_id=source_handle.machine_id,
            backend_type=source_handle.backend_type,
        )

        # Path A: Native OpenSOL Layer-1 Sandbox.fork() (memory_and_fs or native fs fork)
        if actual_fidelity == "memory_and_fs" or (
            fork_caps is not None and not fork_caps.get("preserves_memory", False)
        ):
            if actual_fidelity == "memory_and_fs":
                await self._assert_daemon_idle_for_full_state_derivation(source_handle, resolved)

            async with await self.acquire(
                source_handle, enable_keepalive=False, profile=resolved
            ) as lease:
                if lease.sandbox is None:
                    raise MachineUnsupportedError(
                        f"Machine '{source_handle.machine_id}' has no Layer-1 sandbox "
                        "for native fork"
                    )
                try:
                    child_sandbox = await lease.sandbox.fork()
                except Exception as exc:
                    raise self._map_opensol_error(
                        exc,
                        opensol_mod,
                        operation="fork",
                        backend_type=source_handle.backend_type,
                        machine_id=source_handle.machine_id,
                        ownership_mode="managed",
                    ) from exc

            await self._ensure_sandbox_started_and_running(
                child_sandbox,
                opensol_mod,
                timeout_seconds=resolved.readiness_timeout_seconds,
                backend_type=source_handle.backend_type,
                machine_id=target_machine_id,
                ownership_mode="managed",
                compensate_delete=True,
            )
            child_sandbox_id = str(getattr(child_sandbox.ref, "id", ""))
            child_caps = project_machine_capabilities(
                entry.full_capabilities,
                profile=resolved,
                ownership_mode="managed",
                connection_caps_override=entry.connection_caps,
                process_manager_caps_override=entry.pm_caps,
                local_workspace_managed=False,
            )
            child_handle = MachineHandle(
                machine_id=target_machine_id,
                backend_type=source_handle.backend_type,
                namespace=target_namespace,
                resource_group_id=target_resource_group_id,
                ownership_mode="managed",
                profile_id=resolved.profile_id,
                sandbox_id=child_sandbox_id,
                capabilities=child_caps,
            )
            self.bind_machine_profile(
                target_machine_id,
                resolved,
                namespace=target_namespace,
                resource_group_id=target_resource_group_id,
            )
            # Enforce post-fork ephemeral hygiene on both memory_and_fs and native fs forks.
            if resolved.daemon_dial.mode != "none":
                try:
                    await self._reset_child_ephemeral_state(child_handle, resolved)
                except BaseException:
                    try:
                        await self.destroy(child_handle)
                    finally:
                        self._clear_machine_runtime_state(target_machine_id)
                        self._evict_orphaned_pool_entry(resolved)
                    raise
            return ForkResult(
                handle=child_handle,
                actual_fidelity=actual_fidelity,
                capabilities=child_caps,
            )

        # Path B: filesystem_only fork via sanitized workspace copy (local or O4 archive)
        child_handle = await self.create(
            MachineCreateSpec(
                machine_id=target_machine_id,
                namespace=target_namespace,
                resource_group_id=target_resource_group_id,
                backend_type=source_handle.backend_type,
                ownership_mode="managed",
                profile=resolved,
            )
        )
        try:
            await self._copy_filesystem_sanitized(
                source_handle=source_handle,
                target_handle=child_handle,
                profile=resolved,
            )
        except BaseException:
            try:
                await self.destroy(child_handle)
            finally:
                self._clear_machine_runtime_state(target_machine_id)
                self._evict_orphaned_pool_entry(resolved)
            raise

        child_caps = child_handle.capabilities or self.capabilities(
            source_handle.backend_type,
            profile=resolved,
            ownership_mode="managed",
            machine_id=target_machine_id,
        )
        return ForkResult(
            handle=child_handle,
            actual_fidelity="filesystem_only",
            capabilities=child_caps,
        )

    async def create_snapshot(
        self,
        source_handle: MachineHandle,
        *,
        fidelity: RequestedForkFidelity = "auto",
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        profile: MachineBackendProfile | None = None,
    ) -> LogicalSnapshotResult:
        """Capture an immutable logical ``Snapshot`` fork point from ``source_handle``."""
        if source_handle.ownership_mode == "attached":
            raise MachineUnsupportedError(
                f"Attached machine '{source_handle.machine_id}' does not support snapshots",
                details={"machine_id": source_handle.machine_id, "ownership_mode": "attached"},
            )

        self._require_opensol()
        resolved = self._resolve_profile(
            source_handle.backend_type,
            machine_id=source_handle.machine_id,
            profile_id=source_handle.profile_id,
            explicit=profile,
            ownership_mode="managed",
        )
        try:
            return await self._create_snapshot_with_profile(
                source_handle,
                resolved=resolved,
                fidelity=fidelity,
                label=label,
                metadata=metadata,
            )
        finally:
            self._evict_orphaned_pool_entry(resolved)

    async def _create_snapshot_with_profile(
        self,
        source_handle: MachineHandle,
        *,
        resolved: MachineBackendProfile,
        fidelity: RequestedForkFidelity,
        label: str | None,
        metadata: Mapping[str, Any] | None,
    ) -> LogicalSnapshotResult:
        entry = self._get_or_create_pooled_backend(resolved)
        local_managed = self._is_local_managed_host(
            entry.full_capabilities, resolved, "managed"
        )
        _fork_caps, transfer_caps = _extract_fork_and_transfer_caps(entry)

        # OpenSOL currently has no native immutable memory_and_fs snapshot capture API;
        # compute filesystem_only capture strictly from real archive/local transfer paths.
        can_snap_mem = False
        can_snap_fs = bool((transfer_caps and transfer_caps.get("archive", False)) or local_managed)
        actual_fidelity = self._resolve_derivation_fidelity(
            requested=fidelity,
            can_memory_and_fs=can_snap_mem,
            can_filesystem_only=can_snap_fs,
            operation="snapshot",
            machine_id=source_handle.machine_id,
            backend_type=source_handle.backend_type,
        )

        labels: dict[str, str] = {}
        if label:
            labels["label"] = label
        if isinstance(metadata, Mapping):
            for k, v in metadata.items():
                labels[k] = str(v)

        if local_managed:
            if self._snapshot_backend is None:
                raise MachineConfigError("PortableSnapshotBackend is not configured")
            layout = await self._ensure_local_workspace_exists(source_handle)
            extra_excludes = extra_exclude_prefixes(
                source_handle, resolved, layout["workspace_dir"]
            )
            meta = await self._snapshot_backend.create_snapshot(
                source_dir=layout["workspace_dir"],
                namespace=source_handle.namespace,
                resource_group_id=source_handle.resource_group_id,
                machine_id=source_handle.machine_id,
                labels=labels,
                exclude_prefixes=extra_excludes,
            )
            return LogicalSnapshotResult(
                snapshot_ref=meta.snapshot_ref,
                actual_fidelity=actual_fidelity,
                size_bytes=meta.size_bytes,
                sha256=meta.sha256,
                metadata={
                    "file_count": meta.file_count,
                    "excluded_count": meta.excluded_count,
                    "labels": dict(meta.labels),
                },
            )

        # Remote OpenSOL backend with O4 archive transfer: stream export_archive -> ArtifactStore.
        if self._artifact_store is None:
            raise MachineConfigError(
                "ArtifactStore is required to persist archive-backed logical Snapshots"
            )
        workspace_path = resolve_workspace_root(source_handle, resolved)
        (
            artifact_uri,
            size_bytes,
            digest,
            kept,
            excluded,
        ) = await self._export_sanitized_archive_to_store(
            source_handle,
            workspace_path=workspace_path,
            profile=resolved,
        )
        return LogicalSnapshotResult(
            snapshot_ref=artifact_uri,
            actual_fidelity=actual_fidelity,
            size_bytes=size_bytes,
            sha256=digest,
            metadata={
                "file_count": kept,
                "excluded_count": excluded,
                "labels": labels,
            },
        )

    async def _copy_filesystem_sanitized(
        self,
        *,
        source_handle: MachineHandle,
        target_handle: MachineHandle,
        profile: MachineBackendProfile,
    ) -> None:
        """Copy workspace files from source to target excluding OAR & tunnel state."""
        if source_handle.local_layout and target_handle.local_layout:
            src_ws = source_handle.local_layout["workspace_dir"]
            dst_ws = target_handle.local_layout["workspace_dir"]
            extra_excludes = extra_exclude_prefixes(source_handle, profile, src_ws)
            await anyio.to_thread.run_sync(
                functools.partial(
                    copy_directory_sanitized_sync,
                    Path(src_ws),
                    Path(dst_ws),
                    exclude_prefixes=extra_excludes,
                )
            )
            return

        opensol_mod = self._require_opensol()
        workspace_path = resolve_workspace_root(source_handle, profile)
        extra_excludes = extra_exclude_prefixes(source_handle, profile, workspace_path)

        async with await self.acquire(
            source_handle, enable_keepalive=False, profile=profile
        ) as src_lease:
            if src_lease.connection is None:
                raise MachineUnsupportedError("Source machine has no Connection for archive export")
            try:
                raw_stream = await src_lease.connection.export_archive(workspace_path)
                raw_tar = await collect_async_stream(
                    raw_stream, max_bytes=DEFAULT_MAX_ARCHIVE_BYTES
                )
            except MachineError:
                raise
            except Exception as exc:
                mapped = await self._map_ambiguous_not_found(
                    exc,
                    opensol_mod,
                    handle=source_handle,
                    sandbox=src_lease.sandbox,
                    operation="export_archive",
                )
                raise mapped from exc

        clean_tar, _, _ = await anyio.to_thread.run_sync(
            functools.partial(
                sanitize_tar_bytes, raw_tar, exclude_prefixes=extra_excludes
            )
        )

        async with await self.acquire(
            target_handle, enable_keepalive=False, profile=profile
        ) as dst_lease:
            if dst_lease.connection is None:
                raise MachineUnsupportedError("Target machine has no Connection for archive import")
            try:
                await dst_lease.connection.import_archive(
                    workspace_path, iter_bytes_chunks(clean_tar)
                )
            except MachineError:
                raise
            except Exception as exc:
                mapped = await self._map_ambiguous_not_found(
                    exc,
                    opensol_mod,
                    handle=target_handle,
                    sandbox=dst_lease.sandbox,
                    operation="import_archive",
                )
                raise mapped from exc

    async def _export_sanitized_archive_to_store(
        self,
        handle: MachineHandle,
        *,
        workspace_path: str,
        profile: MachineBackendProfile,
    ) -> tuple[str, int, str, int, int]:
        assert self._artifact_store is not None
        opensol_mod = self._require_opensol()
        extra_excludes = extra_exclude_prefixes(handle, profile, workspace_path)
        async with await self.acquire(handle, enable_keepalive=False, profile=profile) as lease:
            if lease.connection is None:
                raise MachineUnsupportedError("Machine has no Connection for export_archive")
            try:
                raw_stream = await lease.connection.export_archive(workspace_path)
                raw_tar = await collect_async_stream(
                    raw_stream, max_bytes=DEFAULT_MAX_ARCHIVE_BYTES
                )
            except MachineError:
                raise
            except Exception as exc:
                mapped = await self._map_ambiguous_not_found(
                    exc,
                    opensol_mod,
                    handle=handle,
                    sandbox=lease.sandbox,
                    operation="export_archive",
                )
                raise mapped from exc

        archive_bytes, kept, excluded = await anyio.to_thread.run_sync(
            functools.partial(
                filter_and_compress_tar_bytes, raw_tar, exclude_prefixes=extra_excludes
            )
        )
        digest = hashlib.sha256(archive_bytes).hexdigest()
        filename = f"snapshot-{handle.machine_id}.tar.zst"
        artifact_uri = await write_artifact_blob(
            self._artifact_store,
            namespace=handle.namespace,
            resource_group_id=handle.resource_group_id,
            filename=filename,
            mime="application/zstd",
            data=archive_bytes,
            http_client=self._http.get(),
        )
        return artifact_uri, len(archive_bytes), digest, kept, excluded

    async def _restore_snapshot_into_handle(
        self,
        handle: MachineHandle,
        *,
        snapshot_ref: str,
        namespace: str,
        profile: MachineBackendProfile,
        snapshot_fidelity: ForkFidelity | None = None,
    ) -> None:
        if not snapshot_ref.startswith("artifact://"):
            raise MachineUnsupportedError(
                f"Unsupported non-artifact snapshot reference '{snapshot_ref}' on machine "
                f"'{handle.machine_id}' ({handle.backend_type})",
                details={
                    "machine_id": handle.machine_id,
                    "backend_type": handle.backend_type,
                    "snapshot_ref": snapshot_ref,
                },
            )

        if handle.local_layout and self._snapshot_backend is not None:
            await self._snapshot_backend.restore_snapshot(
                snapshot_ref=snapshot_ref,
                namespace=namespace,
                dest_dir=handle.local_layout["workspace_dir"],
            )
        else:
            if self._artifact_store is None:
                raise MachineConfigError("ArtifactStore is required to restore snapshot")
            archive_bytes, _ = await read_artifact_blob(
                self._artifact_store,
                namespace=namespace,
                artifact_uri=snapshot_ref,
                http_client=self._http.get(),
            )
            clean_tar = await anyio.to_thread.run_sync(
                decompress_and_validate_tar_zst, archive_bytes
            )
            opensol_mod = self._require_opensol()
            workspace_path = resolve_workspace_root(handle, profile)
            async with await self.acquire(
                handle, enable_keepalive=False, profile=profile
            ) as lease:
                if lease.connection is None:
                    raise MachineUnsupportedError("Machine has no Connection for import_archive")
                try:
                    await lease.connection.import_archive(
                        workspace_path, iter_bytes_chunks(clean_tar)
                    )
                except MachineError:
                    raise
                except Exception as exc:
                    mapped = await self._map_ambiguous_not_found(
                        exc,
                        opensol_mod,
                        handle=handle,
                        sandbox=lease.sandbox,
                        operation="import_archive",
                    )
                    raise mapped from exc

        if snapshot_fidelity == "memory_and_fs":
            await self._reset_child_ephemeral_state(handle, profile)

    # ------------------------------------------------------------------
    # Layered File Transfer: OpenSOL O4 Connection.transfer (Overlay §2.1)
    # ------------------------------------------------------------------

    async def transfer_read_file(
        self,
        handle: MachineHandle,
        path: str,
        *,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read a single workspace file via OpenSOL O4 ``Connection.download_file``."""
        return await run_transfer_read_file(self, handle, path, offset=offset, limit=limit)

    async def transfer_write_file(
        self,
        handle: MachineHandle,
        path: str,
        data: bytes,
    ) -> dict[str, Any]:
        """Write a single workspace file via OpenSOL O4 ``Connection.upload_file``."""
        return await run_transfer_write_file(self, handle, path, data)

    async def transfer_download_file(
        self,
        handle: MachineHandle,
        path: str,
        *,
        max_binary_bytes: int = 16 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Download binary file bytes via OpenSOL O4 ``Connection.download_file``."""
        return await run_transfer_download_file(
            self, handle, path, max_binary_bytes=max_binary_bytes
        )

    # ------------------------------------------------------------------
    # Optional Layer-3 ProcessManager & Terminal Operations
    # ------------------------------------------------------------------

    async def process_operation(
        self,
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
        return await run_process_operation(self, handle, action=action, params=params)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def backend_view(self, backend_type: str) -> OpenSolBackendView:
        """Return a ``MachineBackend`` view bound to ``backend_type`` on this runtime."""
        return OpenSolBackendView(self, backend_type)

    async def aclose(self) -> None:
        """Stop all locally managed daemons & SSH forwarders, clear pools, and close HTTP."""
        async with self._daemon_lock:
            daemons = list(self._daemon_procs.values())
            self._daemon_procs.clear()
            forwards = list(self._ssh_forward_procs.values())
            self._ssh_forward_procs.clear()
        cancelled: asyncio.CancelledError | None = None
        try:
            for managed in daemons:
                try:
                    await terminate_process_group(managed.proc)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            for fwd in forwards:
                try:
                    await terminate_process_group(fwd.proc, stderr_task=fwd.stderr_task)
                except asyncio.CancelledError as exc:
                    cancelled = exc
        finally:
            self._backend_pool.clear()
            self._profiles_by_machine.clear()
            self._machine_scope.clear()
            self._profiles_by_id.clear()
            self._default_profile_by_backend.clear()
            self._boot_profile_ids.clear()
            self._boot_profile_fingerprints.clear()
            self._boot_default_backends.clear()
            self._shared_profile_ids.clear()
            self._shared_default_backends.clear()
            self._daemon_caps_by_machine.clear()
            self._process_pty_by_key.clear()
            self._process_pty_mut_gen_by_key.clear()
            self._active_leases_by_machine.clear()
            try:
                await self._http.aclose()
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
        if cancelled is not None:
            raise cancelled


class OpenSolBackendView:
    """Thin ``MachineBackend`` facade binding one ``backend_type`` to ``OpenSolMachineRuntime``."""

    def __init__(self, runtime: OpenSolMachineRuntime, backend_type: str) -> None:
        self._runtime = runtime
        self._backend_type = backend_type

    @property
    def backend_type(self) -> str:
        return self._backend_type

    @property
    def runtime(self) -> OpenSolMachineRuntime:
        return self._runtime

    def capabilities(
        self,
        *,
        profile: MachineBackendProfile | None = None,
        profile_id: str | None = None,
        ownership_mode: MachineOwnershipMode | None = None,
        machine_id: str | None = None,
    ) -> MachineCapabilities:
        return self._runtime.capabilities(
            self._backend_type,
            profile=profile,
            profile_id=profile_id,
            ownership_mode=ownership_mode,
            machine_id=machine_id,
        )

    async def acquire(
        self,
        handle: MachineHandle,
        *,
        profile: MachineBackendProfile | None = None,
        enable_keepalive: bool = False,
        keepalive_interval_seconds: float | None = None,
    ) -> MachineLease:
        return await self._runtime.acquire(
            handle,
            profile=profile,
            enable_keepalive=enable_keepalive,
            keepalive_interval_seconds=keepalive_interval_seconds,
        )

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        return await self._runtime.create(spec)

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        return await self._runtime.inspect(handle)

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
        return await self._runtime.exec(
            handle,
            command,
            cwd=cwd,
            env=env,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            shell=shell,
            max_output_bytes=max_output_bytes,
        )

    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        await self._runtime.keep_alive(handle, ttl_seconds=ttl_seconds)

    async def stop_idle(self, handle: MachineHandle) -> bool:
        return await self._runtime.stop_idle(handle)

    async def stop_idle_status(self, handle: MachineHandle) -> StopIdleStatus:
        return await self._runtime.stop_idle_status(handle)

    async def get_control_endpoint(
        self,
        handle: MachineHandle,
        *,
        dial_mode: DaemonDialMode | None = None,
    ) -> ControlEndpoint:
        return await self._runtime.get_control_endpoint(handle, dial_mode=dial_mode)

    async def fork_machine(
        self,
        source_handle: MachineHandle,
        *,
        target_machine_id: str,
        target_resource_group_id: str,
        target_namespace: str,
        fidelity: RequestedForkFidelity = "auto",
        profile: MachineBackendProfile | None = None,
    ) -> ForkResult:
        return await self._runtime.fork_machine(
            source_handle,
            target_machine_id=target_machine_id,
            target_resource_group_id=target_resource_group_id,
            target_namespace=target_namespace,
            fidelity=fidelity,
            profile=profile,
        )

    async def create_snapshot(
        self,
        source_handle: MachineHandle,
        *,
        fidelity: RequestedForkFidelity = "auto",
        label: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        profile: MachineBackendProfile | None = None,
    ) -> LogicalSnapshotResult:
        return await self._runtime.create_snapshot(
            source_handle,
            fidelity=fidelity,
            label=label,
            metadata=metadata,
            profile=profile,
        )

    async def transfer_read_file(
        self,
        handle: MachineHandle,
        path: str,
        *,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return await self._runtime.transfer_read_file(handle, path, offset=offset, limit=limit)

    async def transfer_write_file(
        self,
        handle: MachineHandle,
        path: str,
        data: bytes,
    ) -> dict[str, Any]:
        return await self._runtime.transfer_write_file(handle, path, data)

    async def transfer_download_file(
        self,
        handle: MachineHandle,
        path: str,
        *,
        max_binary_bytes: int = 16 * 1024 * 1024,
    ) -> dict[str, Any]:
        return await self._runtime.transfer_download_file(
            handle, path, max_binary_bytes=max_binary_bytes
        )

    async def process_operation(
        self,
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
        return await self._runtime.process_operation(handle, action=action, params=params)

    async def detach(self, handle: MachineHandle) -> None:
        await self._runtime.detach(handle)

    async def destroy(self, handle: MachineHandle) -> None:
        await self._runtime.destroy(handle)

    async def aclose(self) -> None:
        """No-op on shared view; the underlying runtime is closed by ``MachineBackendRegistry``."""
        return None


__all__ = [
    "OpenSolBackendView",
    "OpenSolMachineRuntime",
    "StopIdleStatus",
    "sanitize_content_disposition_filename",
]
