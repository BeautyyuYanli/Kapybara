"""Open, dynamic ``MachineBackendRegistry`` backed by generic ``OpenSolMachineRuntime``.

Zero closed vendor enums:
- Every OpenSOL backend discovered by ``opensol.list_backends()`` (or configured
  via a registered ``MachineBackendProfile``) is served dynamically by a single
  shared ``OpenSolMachineRuntime``.
- Host integrations can still register custom or proprietary ``MachineBackend``
  implementations (taking precedence over OpenSOL backends of the same name).
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from kaly.spi.protocols import ArtifactStore

from .backend import (
    DaemonDialConfig,
    MachineBackend,
    MachineBackendProfile,
    MachineCapabilities,
    MachineConfigError,
    MachineOwnershipMode,
    project_machine_capabilities,
)
from .opensol_runtime import OpenSolBackendView, OpenSolMachineRuntime
from .snapshots import PortableSnapshotBackend


class MachineBackendRegistry:
    """Open registry mapping ``backend_type`` strings to ``MachineBackend`` instances."""

    def __init__(self, *, opensol_runtime: OpenSolMachineRuntime | None = None) -> None:
        self._backends: dict[str, MachineBackend] = {}
        self._opensol_runtime = opensol_runtime

    @property
    def opensol_runtime(self) -> OpenSolMachineRuntime | None:
        """Underlying shared generic ``OpenSolMachineRuntime``, if attached."""
        return self._opensol_runtime

    def register(self, backend: MachineBackend, *, replace: bool = False) -> None:
        """Register an explicit custom ``MachineBackend`` under ``backend.backend_type``."""
        key = backend.backend_type.strip()
        if not key:
            raise MachineConfigError("backend_type must be a non-empty string")
        if key in self._backends and not replace:
            raise MachineConfigError(
                f"MachineBackend '{key}' is already registered; pass replace=True to override"
            )
        self._backends[key] = backend

    def get(self, backend_type: str) -> MachineBackend:
        """Resolve ``backend_type`` from custom registrations or ``OpenSolMachineRuntime``."""
        backend = self._backends.get(backend_type)
        if backend is not None:
            return backend
        if self._opensol_runtime is not None and self._opensol_runtime.supports_backend(
            backend_type
        ):
            return OpenSolBackendView(self._opensol_runtime, backend_type)
        raise MachineConfigError(
            f"Unknown machine backend '{backend_type}'",
            details={"backend_type": backend_type, "registered": list(self.registered_types())},
        )

    def list_backends(self) -> list[dict[str, Any]]:
        """Return OpenSOL ``list_backends()`` descriptors merged with custom registered backends."""
        by_name: dict[str, dict[str, Any]] = {}
        if self._opensol_runtime is not None:
            for desc in self._opensol_runtime.list_backends():
                name = str(desc.get("backend") or "")
                if name:
                    by_name[name] = {**dict(desc), "custom": False}
        for name, backend in self._backends.items():
            caps = backend.capabilities()
            raw_opensol = caps.opensol_raw
            raw_backend_caps = (
                dict(raw_opensol["backend"])
                if isinstance(raw_opensol.get("backend"), Mapping)
                else {
                    "sandboxes": "required" if caps.ownership_mode == "managed" else None,
                    "connection": "required" if caps.exec.cancellation != "none" else None,
                    "processes": "required" if caps.processes.get("enabled") else None,
                    "connection_dependency": None,
                }
            )
            by_name[name] = {
                "backend": name,
                "custom": True,
                "capabilities": raw_backend_caps,
                "sandbox_manager": raw_opensol.get("sandbox_manager"),
                "connection": raw_opensol.get("connection"),
                "process_manager": raw_opensol.get("process_manager"),
                "projected_capabilities": caps.to_dict(),
            }
        return list(by_name.values())

    def list_capabilities(
        self,
        *,
        ownership_mode: MachineOwnershipMode | None = None,
    ) -> dict[str, MachineCapabilities]:
        """Return static ``MachineCapabilities`` for every known backend (zero I/O)."""
        out: dict[str, MachineCapabilities] = {}
        if self._opensol_runtime is not None:
            for desc in self._opensol_runtime.list_backends():
                name = str(desc.get("backend") or "")
                if name:
                    out[name] = self._opensol_runtime.capabilities(
                        name, ownership_mode=ownership_mode
                    )
        for key, backend in self._backends.items():
            out[key] = backend.capabilities(ownership_mode=ownership_mode)
        return out

    def registered_types(self) -> tuple[str, ...]:
        """Return all known ``backend_type`` keys (custom + OpenSOL discovered)."""
        seen: dict[str, None] = {}
        if self._opensol_runtime is not None:
            try:
                for desc in self._opensol_runtime.list_backends():
                    name = str(desc.get("backend") or "")
                    if name:
                        seen[name] = None
            except Exception:
                pass
        for key in self._backends:
            seen[key] = None
        return tuple(seen)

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
        """Evict pooled ``AsyncBackend`` handles on credential rotation or scoped revocation."""
        evicted = 0
        if self._opensol_runtime is not None:
            evicted += self._opensol_runtime.evict_credentials(
                profile_id=profile_id,
                credential_fingerprint=credential_fingerprint,
                resource_group_ids=resource_group_ids,
                machine_ids=machine_ids,
                namespace=namespace,
                preserve_gc_profiles=preserve_gc_profiles,
            )
        for backend in self._backends.values():
            evict_fn = getattr(backend, "evict_credentials", None)
            if callable(evict_fn):
                res = evict_fn(
                    profile_id=profile_id, credential_fingerprint=credential_fingerprint
                )
                if isinstance(res, int):
                    evicted += res
        return evicted

    def __contains__(self, backend_type: object) -> bool:
        if not isinstance(backend_type, str):
            return False
        if backend_type in self._backends:
            return True
        if self._opensol_runtime is not None:
            return self._opensol_runtime.supports_backend(backend_type)
        return False

    async def aclose(self) -> None:
        """Close all registered custom backends and the shared ``OpenSolMachineRuntime``."""
        for backend in self._backends.values():
            aclose = getattr(backend, "aclose", None)
            if callable(aclose):
                await aclose()
        if self._opensol_runtime is not None:
            await self._opensol_runtime.aclose()


def list_opensol_backends_static(opensol_module: Any | None = None) -> list[dict[str, Any]]:
    """Zero-I/O helper for Gateway/API routes to list available OpenSOL backends."""
    mod = opensol_module if opensol_module is not None else importlib.import_module("opensol")
    return [{**dict(item), "custom": False} for item in mod.list_backends()]


def project_static_capabilities_for_backend(
    backend_type: str,
    *,
    ownership_mode: MachineOwnershipMode = "managed",
    opensol_module: Any | None = None,
) -> MachineCapabilities:
    """Zero-I/O fallback capability projection for Gateway serialization when absent in ref."""
    try:
        mod = opensol_module if opensol_module is not None else importlib.import_module("opensol")
        for desc in mod.list_backends():
            if str(desc.get("backend") or "") == backend_type:
                full_caps = {
                    "backend_name": backend_type,
                    "backend": dict(desc.get("capabilities") or {}),
                    "sandbox_manager": desc.get("sandbox_manager"),
                    "connection": desc.get("connection"),
                    "process_manager": desc.get("process_manager"),
                }
                conn = desc.get("connection")
                is_local_managed = (
                    ownership_mode == "managed"
                    and desc.get("sandbox_manager") is None
                    and isinstance(conn, Mapping)
                    and conn.get("cancellation") == "request_target_termination"
                )
                return project_machine_capabilities(
                    full_caps,
                    ownership_mode=ownership_mode,
                    local_workspace_managed=is_local_managed,
                )
    except Exception:
        pass
    return MachineCapabilities(ownership_mode=ownership_mode)


def extract_static_machine_capabilities(machine: Any) -> dict[str, Any]:
    """Resolve immutable static ``MachineCapabilities`` with zero physical I/O.

    Reads the credential-free ``capabilities`` projection embedded in
    ``machine.machine_ref`` (v1 JSON) when present, falling back to zero-I/O
    static OpenSOL backend descriptor projection for pre-existing rows.
    """
    raw_ref = getattr(machine, "machine_ref", "")
    try:
        decoded = json.loads(raw_ref)
        if isinstance(decoded, Mapping):
            raw_caps = decoded.get("capabilities")
            if isinstance(raw_caps, Mapping):
                return MachineCapabilities.from_dict(raw_caps).to_dict()
    except (TypeError, ValueError):
        pass
    ownership: MachineOwnershipMode = (
        "attached" if getattr(machine, "ownership_mode", "managed") == "attached" else "managed"
    )
    backend_type = str(getattr(machine, "backend_type", "") or "")
    return project_static_capabilities_for_backend(
        backend_type, ownership_mode=ownership
    ).to_dict()


def create_default_registry(
    *,
    profiles: Mapping[str, MachineBackendProfile] | None = None,
    opensol_module: Any | None = None,
    snapshot_backend: PortableSnapshotBackend | None = None,
    artifact_store: ArtifactStore | None = None,
    local_root: str | None = None,
    oar_sessions_root: str | None = None,
    daemon_binary: str = "kaly-machine",
    daemon_args: tuple[str, ...] = (),
) -> MachineBackendRegistry:
    """Create a ``MachineBackendRegistry`` backed by a single generic ``OpenSolMachineRuntime``."""
    profile_map: dict[str, MachineBackendProfile] = (
        dict(profiles) if profiles is not None else {}
    )
    resolved_daemon_args = tuple(daemon_args)

    if "local" not in profile_map and (
        local_root
        or oar_sessions_root
        or daemon_binary != "kaly-machine"
        or bool(resolved_daemon_args)
    ):
        profile_map["local"] = MachineBackendProfile(
            profile_id="local-default",
            backend="local",
            ownership_mode="managed",
            daemon_dial=DaemonDialConfig(
                mode="local_uds",
                port=None,
                daemon_binary=daemon_binary,
                daemon_args=resolved_daemon_args,
                oar_sessions_root=oar_sessions_root,
            ),
            local_root=local_root,
        )

    runtime = OpenSolMachineRuntime(
        profiles=profile_map,
        opensol_module=opensol_module,
        snapshot_backend=snapshot_backend,
        artifact_store=artifact_store,
        default_local_root=local_root,
        default_oar_sessions_root=oar_sessions_root,
        default_daemon_binary=daemon_binary,
        default_daemon_args=resolved_daemon_args,
    )
    return MachineBackendRegistry(opensol_runtime=runtime)


__all__ = [
    "MachineBackendRegistry",
    "create_default_registry",
    "extract_static_machine_capabilities",
    "list_opensol_backends_static",
    "project_static_capabilities_for_backend",
]
