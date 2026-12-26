"""Core MachineBackend contracts, error hierarchy, capabilities, and data models.

Defines the host-agnostic Kaly logical Machine abstraction aligned with Tier-1
``packages/opensol`` (Design 04 & Design 06):
- Immutable ``ownership_mode`` (``managed | attached``) and honest 4-state
  lifecycle (``active | retired | destroyed | detached``).
- Orthogonal ``MachineBackendProfile`` (zero closed vendor enums).
- Credential-free ``MachineHandle`` serialized to deterministic v1 ``machine_ref`` JSON.
- Single-source-of-truth static ``MachineCapabilities`` projected solely from
  OpenSOL ``.inspect_capabilities()`` (without ``extra="forbid"``; unknown fields
  flow through into ``opensol_raw``).
- Unified ``MachineSource`` (``None | machine | snapshot``) and honest
  ``ForkFidelity`` (``memory_and_fs | filesystem_only | none``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TypedDict, get_args, runtime_checkable

from kaly.spi.plumbing import is_sensitive_key

# ---------------------------------------------------------------------------
# Literals & Capability Projection
# ---------------------------------------------------------------------------

MachineOwnershipMode = Literal["managed", "attached"]
SleepBehavior = Literal["never", "ephemeral", "hibernate_on_idle"]
ForkFidelity = Literal["memory_and_fs", "filesystem_only", "none"]
RequestedForkFidelity = Literal["auto", "memory_and_fs", "filesystem_only"]
FilesVia = Literal["opensol_transfer", "none"]

VALID_OWNERSHIP_MODES: frozenset[str] = frozenset(get_args(MachineOwnershipMode))
VALID_FORK_FIDELITIES: frozenset[str] = frozenset(get_args(ForkFidelity))
VALID_REQUESTED_FORK_FIDELITIES: frozenset[str] = frozenset(get_args(RequestedForkFidelity))


class MachineSourceFromMachine(TypedDict, total=False):
    """Unified creation source deriving directly from an existing Machine."""

    kind: Literal["machine"]
    machine_id: str
    fidelity: RequestedForkFidelity


class MachineSourceFromSnapshot(TypedDict):
    """Unified creation source deriving from an immutable logical Snapshot."""

    kind: Literal["snapshot"]
    snapshot_id: str


MachineSource = MachineSourceFromMachine | MachineSourceFromSnapshot | None


def project_sleep_behavior(stop_capabilities: Mapping[str, Any] | None) -> SleepBehavior:
    """Project OpenSOL ``SandboxCapabilities["stop"]`` onto unified Kaly ``SleepBehavior``.

    - ``stop is None`` -> ``"never"`` (always-on / attached backends)
    - ``stop["preserves_memory"] is True`` -> ``"hibernate_on_idle"``
    - ``stop["preserves_memory"] is False`` -> ``"ephemeral"``
    """
    if not isinstance(stop_capabilities, Mapping):
        return "never"
    if bool(stop_capabilities.get("preserves_memory")):
        return "hibernate_on_idle"
    return "ephemeral"


# ---------------------------------------------------------------------------
# Typed Error Hierarchy
# ---------------------------------------------------------------------------


class MachineError(Exception):
    """Base error for Kaly Machine runtime, snapshot, derivation, and daemon operations."""

    default_code: ClassVar[str] = "machine_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code if code is not None else self.default_code
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}

    def to_dict(self) -> dict[str, Any]:
        """Serialize error fields into a wire-safe dictionary."""
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class MachineLostError(MachineError):
    """Unrecoverable disappearance of a ``managed`` physical Machine instance (LD-7).

    Raised when an underlying managed instance is unilaterally purged/missing
    (``NotFoundError``) or enters a terminal dead state (``failed``,
    ``completed``). Never raised for ``attached`` external hosts.
    """

    default_code: ClassVar[str] = "machine_lost"


class MachineUnavailableError(MachineError):
    """Transient connectivity, timeout, permission, auth, or startup failure.

    Must never be misclassified as ``MachineLostError``.
    """

    default_code: ClassVar[str] = "machine_unavailable"


class MachineConfigError(MachineError):
    """Invalid backend configuration, unsupported dial mode, or malformed machine ref."""

    default_code: ClassVar[str] = "machine_config_error"


class MachineUnsupportedError(MachineError):
    """Requested capability or fidelity is not supported by this Machine (HTTP 400)."""

    default_code: ClassVar[str] = "unsupported"


class SnapshotError(MachineError):
    """Snapshot archive/restore failure, traversal rejection, or blob transfer error."""

    default_code: ClassVar[str] = "snapshot_error"


# ---------------------------------------------------------------------------
# Orthogonal Tier-1 OpenSOL Profile Configuration
# ---------------------------------------------------------------------------


_FORBIDDEN_LEGACY_PROFILE_KEYS: frozenset[str] = frozenset(
    {
        "config_json",
        "default_spec_json",
        "transport_dial_mode",
        "oar_landlock",
        "snapshot_ref",
        "existing_workspace_ref",
    }
)


def _parse_strict_int(
    raw: Any,
    field_name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        if isinstance(raw, str):
            try:
                val = int(raw.strip())
            except ValueError as exc:
                raise MachineConfigError(
                    f"Invalid integer for '{field_name}': {raw!r}"
                ) from exc
        else:
            raise MachineConfigError(f"Expected integer for '{field_name}', got {raw!r}")
    else:
        val = raw
    if min_value is not None and val < min_value:
        raise MachineConfigError(f"'{field_name}' must be >= {min_value}, got {val}")
    if max_value is not None and val > max_value:
        raise MachineConfigError(f"'{field_name}' must be <= {max_value}, got {val}")
    return val


def _parse_strict_positive_float(raw: Any, field_name: str) -> float:
    if isinstance(raw, bool):
        raise MachineConfigError(f"Expected positive number for '{field_name}', got bool {raw!r}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise MachineConfigError(f"Invalid number for '{field_name}': {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise MachineConfigError(f"'{field_name}' must be finite and > 0, got {raw!r}")
    return val


@dataclass(frozen=True)
class MachineBackendProfile:
    """Orthogonal Tier-1 OpenSOL ephemeral Machine profile held strictly in memory (LD-6)."""

    profile_id: str
    backend: str
    ownership_mode: MachineOwnershipMode = "managed"
    opensol_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
    default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    opensol_connection_config: Mapping[str, Any] | None = field(default=None, repr=False)
    opensol_process_manager_config: Mapping[str, Any] | None = field(default=None, repr=False)
    files_mode: Literal["rw", "ro"] = "rw"
    local_root: str | None = None
    idle_stop_ttl_seconds: int = 900
    readiness_timeout_seconds: float = 30.0
    max_keep_awake_seconds: int = 3600

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MachineBackendProfile:
        """Parse an admission or runtime mapping into ``MachineBackendProfile``."""
        legacy = sorted(k for k in raw if k in _FORBIDDEN_LEGACY_PROFILE_KEYS)
        if legacy:
            raise MachineConfigError(
                f"Removed legacy MachineBackendProfile field(s): {', '.join(legacy)}",
                details={"legacy_fields": legacy},
            )
        backend = str(raw.get("backend") or "").strip()
        if not backend:
            raise MachineConfigError("MachineBackendProfile requires a non-empty 'backend'")
        ownership_raw = str(raw.get("ownership_mode") or "managed").strip()
        if ownership_raw not in VALID_OWNERSHIP_MODES:
            raise MachineConfigError(
                f"Invalid ownership_mode '{ownership_raw}'; expected 'managed' or 'attached'"
            )
        files_mode_raw = str(raw.get("files_mode") or "rw").strip()
        if files_mode_raw not in ("rw", "ro"):
            raise MachineConfigError(
                f"Invalid files_mode '{files_mode_raw}'; expected 'rw' or 'ro'"
            )
        profile_id = str(raw.get("profile_id") or raw.get("name") or f"{backend}-profile")
        opensol_cfg = raw.get("opensol_config")
        default_spec = raw.get("default_sandbox_spec")
        conn_cfg = raw.get("opensol_connection_config")
        pm_cfg = raw.get("opensol_process_manager_config")
        return cls(
            profile_id=profile_id,
            backend=backend,
            ownership_mode=ownership_raw,  # type: ignore[arg-type]
            opensol_config=dict(opensol_cfg) if isinstance(opensol_cfg, Mapping) else {},
            default_sandbox_spec=dict(default_spec) if isinstance(default_spec, Mapping) else {},
            opensol_connection_config=dict(conn_cfg) if isinstance(conn_cfg, Mapping) else None,
            opensol_process_manager_config=dict(pm_cfg) if isinstance(pm_cfg, Mapping) else None,
            files_mode=files_mode_raw,  # type: ignore[arg-type]
            local_root=str(raw["local_root"]) if raw.get("local_root") else None,
            idle_stop_ttl_seconds=_parse_strict_int(
                raw.get("idle_stop_ttl_seconds", 900),
                "idle_stop_ttl_seconds",
                min_value=0,
            ),
            readiness_timeout_seconds=_parse_strict_positive_float(
                raw.get("readiness_timeout_seconds", 30.0),
                "readiness_timeout_seconds",
            ),
            max_keep_awake_seconds=_parse_strict_int(
                raw.get("max_keep_awake_seconds", 3600),
                "max_keep_awake_seconds",
                min_value=0,
            ),
        )


# ---------------------------------------------------------------------------
# Normalized Static MachineCapabilities (Design Overlay §5.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecCapabilitiesProjection:
    """Normalized static Layer-2 command execution capabilities."""

    supports_stdin: bool = False
    cancellation: str = "none"
    supports_timeout: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "supports_stdin": self.supports_stdin,
            "cancellation": self.cancellation,
            "supports_timeout": self.supports_timeout,
        }


@dataclass(frozen=True)
class FilesCapabilitiesProjection:
    """Normalized static workspace file surface capabilities."""

    enabled: bool = False
    mode: Literal["rw", "ro"] | None = None
    supports_list: bool = False
    via: FilesVia = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "supports_list": self.supports_list,
            "via": self.via,
        }


@dataclass(frozen=True)
class MachineCapabilities:
    """Normalized immutable static capabilities projected solely from Tier-1 OpenSOL."""

    ownership_mode: MachineOwnershipMode = "managed"
    sleep_behavior: SleepBehavior = "never"
    supports_keep_awake: bool = False
    default_idle_sleep_seconds: int | None = None
    max_keep_awake_seconds: int = 3600
    fork_fidelity: ForkFidelity = "none"
    snapshot_fidelity: ForkFidelity = "none"
    exec: ExecCapabilitiesProjection = field(default_factory=ExecCapabilitiesProjection)
    files: FilesCapabilitiesProjection = field(default_factory=FilesCapabilitiesProjection)
    processes: Mapping[str, Any] = field(default_factory=lambda: {"enabled": False})
    opensol_raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def supports_native_set_timeout(self) -> bool:
        """Return True when OpenSOL Layer-1 Sandbox supports native ``set_timeout`` (O1)."""
        sm = self.opensol_raw.get("sandbox_manager")
        if isinstance(sm, Mapping):
            sb = sm.get("sandbox")
            if isinstance(sb, Mapping):
                return sb.get("set_timeout") is True
        return False

    @property
    def supports_port_exposure(self) -> bool:
        """Return True when OpenSOL Layer-1 Sandbox supports ``expose_port`` (O2)."""
        sm = self.opensol_raw.get("sandbox_manager")
        if isinstance(sm, Mapping):
            sb = sm.get("sandbox")
            if isinstance(sb, Mapping):
                return sb.get("port_exposure") is True
        return False

    def to_dict(self) -> dict[str, Any]:
        """Serialize into the canonical API v3 ``capabilities`` JSON object."""
        return {
            "ownership_mode": self.ownership_mode,
            "sleep_behavior": self.sleep_behavior,
            "supports_keep_awake": self.supports_keep_awake,
            "default_idle_sleep_seconds": self.default_idle_sleep_seconds,
            "max_keep_awake_seconds": self.max_keep_awake_seconds,
            "fork_fidelity": self.fork_fidelity,
            "snapshot_fidelity": self.snapshot_fidelity,
            "exec": self.exec.to_dict(),
            "files": self.files.to_dict(),
            "processes": dict(self.processes),
            "opensol_raw": dict(self.opensol_raw),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MachineCapabilities:
        """Parse a normalized ``MachineCapabilities`` mapping (never ``extra="forbid"``)."""
        ownership_raw = str(raw.get("ownership_mode") or "managed")
        ownership: MachineOwnershipMode = (
            "attached" if ownership_raw == "attached" else "managed"
        )
        sleep_raw = str(raw.get("sleep_behavior") or "never")
        sleep: SleepBehavior = (
            sleep_raw  # type: ignore[assignment]
            if sleep_raw in ("never", "ephemeral", "hibernate_on_idle")
            else "never"
        )
        fork_raw = str(raw.get("fork_fidelity") or "none")
        fork_fid: ForkFidelity = (
            fork_raw  # type: ignore[assignment]
            if fork_raw in VALID_FORK_FIDELITIES
            else "none"
        )
        snap_raw = str(raw.get("snapshot_fidelity") or "none")
        snap_fid: ForkFidelity = (
            snap_raw  # type: ignore[assignment]
            if snap_raw in VALID_FORK_FIDELITIES
            else "none"
        )

        raw_exec_val = raw.get("exec")
        raw_exec: Mapping[str, Any] = raw_exec_val if isinstance(raw_exec_val, Mapping) else {}
        exec_proj = ExecCapabilitiesProjection(
            supports_stdin=bool(raw_exec.get("supports_stdin", False)),
            cancellation=str(raw_exec.get("cancellation") or "none"),
            supports_timeout=bool(raw_exec.get("supports_timeout", False)),
        )

        raw_files_val = raw.get("files")
        raw_files: Mapping[str, Any] = raw_files_val if isinstance(raw_files_val, Mapping) else {}
        raw_fmode = raw_files.get("mode")
        fmode: Literal["rw", "ro"] | None = (
            raw_fmode if raw_fmode in ("rw", "ro") else None  # type: ignore[assignment]
        )
        raw_via = str(raw_files.get("via") or "none")
        via: FilesVia = (
            raw_via  # type: ignore[assignment]
            if raw_via in ("opensol_transfer", "none")
            else "none"
        )
        files_proj = FilesCapabilitiesProjection(
            enabled=bool(raw_files.get("enabled", False)),
            mode=fmode,
            supports_list=bool(raw_files.get("supports_list", False)),
            via=via,
        )

        raw_procs = raw.get("processes")
        procs: dict[str, Any] = (
            dict(raw_procs) if isinstance(raw_procs, Mapping) else {"enabled": False}
        )
        procs.setdefault("enabled", False)

        raw_opensol = raw.get("opensol_raw")
        default_idle = raw.get("default_idle_sleep_seconds")
        return cls(
            ownership_mode=ownership,
            sleep_behavior=sleep,
            supports_keep_awake=bool(raw.get("supports_keep_awake", False)),
            default_idle_sleep_seconds=int(default_idle) if default_idle is not None else None,
            max_keep_awake_seconds=int(raw.get("max_keep_awake_seconds", 3600)),
            fork_fidelity=fork_fid,
            snapshot_fidelity=snap_fid,
            exec=exec_proj,
            files=files_proj,
            processes=procs,
            opensol_raw=dict(raw_opensol) if isinstance(raw_opensol, Mapping) else {},
        )


def _strip_sensitive_recursive(value: Any) -> Any:
    """Defensively strip any sensitive keys from metadata before storing in machine_ref."""
    if isinstance(value, Mapping):
        return {
            str(k): _strip_sensitive_recursive(v)
            for k, v in value.items()
            if not is_sensitive_key(str(k))
        }
    if isinstance(value, list):
        return [_strip_sensitive_recursive(item) for item in value]
    return value


CAPABILITY_OVERRIDE_UNSET: Any = object()


def project_machine_capabilities(
    full_opensol_caps: Mapping[str, Any] | None,
    *,
    profile: MachineBackendProfile | None = None,
    ownership_mode: MachineOwnershipMode | None = None,
    connection_caps_override: Any = CAPABILITY_OVERRIDE_UNSET,
    process_manager_caps_override: Any = CAPABILITY_OVERRIDE_UNSET,
    local_workspace_managed: bool = False,
) -> MachineCapabilities:
    """Project Tier-1 OpenSOL ``FullCapabilities`` into ``MachineCapabilities``."""
    raw: dict[str, Any] = dict(full_opensol_caps) if isinstance(full_opensol_caps, Mapping) else {}

    eff_ownership: MachineOwnershipMode = (
        ownership_mode
        if ownership_mode is not None
        else (profile.ownership_mode if profile is not None else "managed")
    )

    sm_val = raw.get("sandbox_manager")
    sm: Mapping[str, Any] | None = sm_val if isinstance(sm_val, Mapping) else None
    sb_val = sm.get("sandbox") if sm is not None else None
    sb: Mapping[str, Any] | None = sb_val if isinstance(sb_val, Mapping) else None

    if connection_caps_override is not CAPABILITY_OVERRIDE_UNSET:
        conn_caps: Mapping[str, Any] | None = (
            connection_caps_override if isinstance(connection_caps_override, Mapping) else None
        )
    else:
        conn_caps = raw.get("connection") if isinstance(raw.get("connection"), Mapping) else None

    if process_manager_caps_override is not CAPABILITY_OVERRIDE_UNSET:
        pm_caps: Mapping[str, Any] | None = (
            process_manager_caps_override
            if isinstance(process_manager_caps_override, Mapping)
            else None
        )
    else:
        pm_caps = (
            raw.get("process_manager") if isinstance(raw.get("process_manager"), Mapping) else None
        )

    # 1. Sleep behavior & keep_awake (Layer-1 physical liveness, orthogonal to Layer-3 processes)
    if eff_ownership == "attached":
        sleep_behavior: SleepBehavior = "never"
    else:
        stop_caps = sb.get("stop") if isinstance(sb, Mapping) else None
        sleep_behavior = project_sleep_behavior(
            stop_caps if isinstance(stop_caps, Mapping) else None
        )

    supports_keep_awake = eff_ownership == "managed" and sleep_behavior != "never"
    max_ka = profile.max_keep_awake_seconds if profile is not None else 3600

    default_idle_sleep: int | None = None
    if sleep_behavior == "hibernate_on_idle":
        raw_spec = profile.default_sandbox_spec if profile is not None else {}
        raw_timeout = raw_spec.get("sandbox_timeout")
        default_idle_sleep = (
            int(raw_timeout)
            if (
                not isinstance(raw_timeout, bool)
                and isinstance(raw_timeout, (int, float))
                and math.isfinite(raw_timeout)
                and raw_timeout > 0
            )
            else 300
        )
    elif sleep_behavior == "ephemeral":
        default_idle_sleep = profile.idle_stop_ttl_seconds if profile is not None else 900

    # 2. Honest ForkFidelity & SnapshotFidelity (O6 structured ForkCapabilities + O4 transfer)
    transfer_caps = (
        conn_caps.get("transfer")
        if isinstance(conn_caps, Mapping) and isinstance(conn_caps.get("transfer"), Mapping)
        else None
    )
    supports_archive_transfer = (
        bool(transfer_caps.get("archive", False)) if transfer_caps else False
    )
    supports_file_transfer = bool(transfer_caps.get("file", False)) if transfer_caps else False

    fork_val = sb.get("fork") if isinstance(sb, Mapping) else None
    fork_caps: Mapping[str, Any] | None = fork_val if isinstance(fork_val, Mapping) else None
    fork_fidelity: ForkFidelity = "none"
    snapshot_fidelity: ForkFidelity = "none"

    if eff_ownership == "managed":
        if fork_caps is not None:
            if bool(fork_caps.get("preserves_memory", False)):
                fork_fidelity = "memory_and_fs"
            else:
                fork_fidelity = "filesystem_only"
        if fork_fidelity == "none" and (supports_archive_transfer or local_workspace_managed):
            fork_fidelity = "filesystem_only"
        # OpenSOL does not expose an immutable memory_and_fs snapshot capture API yet;
        # advertise filesystem_only strictly when archive or managed local capture exists.
        if supports_archive_transfer or local_workspace_managed:
            snapshot_fidelity = "filesystem_only"

    # 3. Layer-2 Exec capabilities
    exec_proj = ExecCapabilitiesProjection(
        supports_stdin=(
            (conn_caps.get("stdin") is not None) if isinstance(conn_caps, Mapping) else False
        ),
        cancellation=(
            str(conn_caps.get("cancellation") or "none")
            if isinstance(conn_caps, Mapping)
            else "none"
        ),
        supports_timeout=(
            bool(conn_caps.get("timeout", False)) if isinstance(conn_caps, Mapping) else False
        ),
    )

    # 4. Unified Tier-1 OpenSOL File Transfer projection (D8)
    files_mode: Literal["rw", "ro"] = profile.files_mode if profile is not None else "rw"
    if supports_file_transfer:
        files_proj = FilesCapabilitiesProjection(
            enabled=True,
            mode=files_mode,
            supports_list=False,
            via="opensol_transfer",
        )
    else:
        files_proj = FilesCapabilitiesProjection(
            enabled=False,
            mode=None,
            supports_list=False,
            via="none",
        )

    # 5. Layer-3 ProcessManager capabilities
    if isinstance(pm_caps, Mapping):
        procs_proj: dict[str, Any] = {"enabled": True, **dict(pm_caps)}
    else:
        procs_proj = {"enabled": False}

    return MachineCapabilities(
        ownership_mode=eff_ownership,
        sleep_behavior=sleep_behavior,
        supports_keep_awake=supports_keep_awake,
        default_idle_sleep_seconds=default_idle_sleep,
        max_keep_awake_seconds=max_ka,
        fork_fidelity=fork_fidelity,
        snapshot_fidelity=snapshot_fidelity,
        exec=exec_proj,
        files=files_proj,
        processes=procs_proj,
        opensol_raw=_strip_sensitive_recursive(raw),
    )


# ---------------------------------------------------------------------------
# Core Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MachineCreateSpec:
    """Creation identity, unified ``source``, and optional per-create overrides."""

    machine_id: str
    namespace: str
    resource_group_id: str
    backend_type: str
    ownership_mode: MachineOwnershipMode = "managed"
    profile: MachineBackendProfile | None = None
    sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    source: MachineSource = None
    # Pre-resolved snapshot metadata when source.kind == "snapshot"
    resolved_snapshot_ref: str | None = None
    resolved_snapshot_fidelity: ForkFidelity | None = None
    resolved_snapshot_backend: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MachineHandle:
    """Credential-free logical Machine handle serialized to v1 ``machine_ref`` JSON."""

    machine_id: str
    backend_type: str
    namespace: str
    resource_group_id: str
    ownership_mode: MachineOwnershipMode = "managed"
    profile_id: str | None = None
    sandbox_id: str | None = None
    local_layout: Mapping[str, str] | None = None
    connection_endpoint: str | None = None
    capabilities: MachineCapabilities | None = None

    def to_machine_ref(self) -> str:
        """Serialize to deterministic, credential-free v1 JSON for ``kaly_machines``."""
        layout_dict: dict[str, str] | None = None
        if self.local_layout is not None:
            layout_dict = {}
            for key, value in self.local_layout.items():
                if is_sensitive_key(key):
                    raise MachineConfigError(
                        f"Refusing to serialize sensitive key '{key}' into machine_ref"
                    )
                layout_dict[key] = value

        sandbox_ref: dict[str, str] | None = None
        if self.sandbox_id is not None:
            sandbox_ref = {"backend": self.backend_type, "id": self.sandbox_id}

        payload: dict[str, Any] = {
            "v": 1,
            "ownership_mode": self.ownership_mode,
            "profile_id": self.profile_id,
            "sandbox_ref": sandbox_ref,
            "local_layout": layout_dict,
            "connection_endpoint": self.connection_endpoint,
        }
        if self.capabilities is not None:
            payload["capabilities"] = _strip_sensitive_recursive(self.capabilities.to_dict())
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def from_machine_ref(
        cls,
        raw: str,
        *,
        machine_id: str,
        backend_type: str,
        namespace: str,
        resource_group_id: str,
        ownership_mode: MachineOwnershipMode | None = None,
    ) -> MachineHandle:
        """Deserialize a v1 ``machine_ref`` JSON string back into a ``MachineHandle``."""
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise MachineConfigError(f"Malformed machine_ref JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise MachineConfigError("machine_ref must decode to a JSON object")
        version = data.get("v")
        if version != 1:
            raise MachineConfigError(f"Unsupported machine_ref version: {version!r}")

        raw_ownership = ownership_mode or data.get("ownership_mode") or "managed"
        if raw_ownership not in VALID_OWNERSHIP_MODES:
            raise MachineConfigError(f"Invalid ownership_mode in machine_ref: {raw_ownership!r}")

        profile_id = data.get("profile_id")
        if profile_id is not None and not isinstance(profile_id, str):
            raise MachineConfigError("machine_ref.profile_id must be a string or null")

        sandbox_id: str | None = None
        sandbox_ref = data.get("sandbox_ref")
        if sandbox_ref is not None:
            if not isinstance(sandbox_ref, dict):
                raise MachineConfigError("machine_ref.sandbox_ref must be an object or null")
            ref_backend = sandbox_ref.get("backend")
            ref_id = sandbox_ref.get("id")
            if not isinstance(ref_backend, str) or not isinstance(ref_id, str) or not ref_id:
                raise MachineConfigError(
                    "machine_ref.sandbox_ref must contain non-empty string 'backend' and 'id'"
                )
            if ref_backend != backend_type:
                raise MachineConfigError(
                    f"machine_ref sandbox_ref.backend '{ref_backend}' does not match "
                    f"expected backend_type '{backend_type}'"
                )
            sandbox_id = ref_id

        local_layout: dict[str, str] | None = None
        raw_layout = data.get("local_layout")
        if raw_layout is not None:
            if not isinstance(raw_layout, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_layout.items()
            ):
                raise MachineConfigError("machine_ref.local_layout must be a string map or null")
            local_layout = dict(raw_layout)

        connection_endpoint = data.get("connection_endpoint")
        if connection_endpoint is not None and not isinstance(connection_endpoint, str):
            raise MachineConfigError("machine_ref.connection_endpoint must be a string or null")

        raw_caps = data.get("capabilities")
        caps = MachineCapabilities.from_dict(raw_caps) if isinstance(raw_caps, Mapping) else None

        return cls(
            machine_id=machine_id,
            backend_type=backend_type,
            namespace=namespace,
            resource_group_id=resource_group_id,
            ownership_mode=raw_ownership,  # type: ignore[arg-type]
            profile_id=profile_id,
            sandbox_id=sandbox_id,
            local_layout=local_layout,
            connection_endpoint=connection_endpoint,
            capabilities=caps,
        )


@dataclass(frozen=True)
class MachineInspectResult:
    """Backend-reported runtime status for a Machine (never synthesized fake sleep)."""

    machine_id: str
    backend_type: str
    state: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecResult:
    """Bounded command execution result returned by ``MachineBackend.exec``."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class FileEntry:
    """Directory entry returned by the Machine daemon ``GET /v1/files/list``."""

    name: str
    path: str
    is_dir: bool
    size: int
    mode: str
    mod_time: str


@dataclass(frozen=True)
class ForkResult:
    """Result of live forking a ``Machine`` into a new mutable child ``Machine``."""

    handle: MachineHandle
    actual_fidelity: ForkFidelity
    capabilities: MachineCapabilities


@dataclass(frozen=True)
class LogicalSnapshotResult:
    """Result of capturing a pure logical immutable ``Snapshot`` fork point."""

    snapshot_ref: str
    actual_fidelity: ForkFidelity
    size_bytes: int = 0
    sha256: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotMetadata:
    """Immutable metadata returned after creating a portable archive snapshot."""

    snapshot_ref: str
    namespace: str
    resource_group_id: str
    machine_id: str | None = None
    size_bytes: int = 0
    sha256: str = ""
    file_count: int = 0
    excluded_count: int = 0
    created_at: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)


class MachineLease:
    """Active in-memory operational lease over a logical Machine.

    Acquiring a lease transparently wakes stopped ``managed`` sandboxes and
    maintains optional in-memory keepalive without holding distributed DB locks.
    Releasing a lease stops ONLY this caller's keepalive task and local handles
    — it NEVER calls ``sandbox.stop()``.
    """

    def __init__(
        self,
        *,
        handle: MachineHandle,
        profile: MachineBackendProfile,
        capabilities: MachineCapabilities,
        opensol_backend: Any = None,
        sandbox: Any = None,
        connection: Any = None,
        process_manager: Any = None,
        on_release: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.handle = handle
        self.profile = profile
        self.capabilities = capabilities
        self.opensol_backend = opensol_backend
        self.sandbox = sandbox
        self.connection = connection
        self.process_manager = process_manager
        self._on_release = on_release
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        """Stop this caller's in-memory keepalive and release handles (never stops sandbox)."""
        if self._released:
            return
        self._released = True
        if self._on_release is not None:
            await self._on_release()

    async def __aenter__(self) -> MachineLease:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.release()


# ---------------------------------------------------------------------------
# Async Protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class MachineBackend(Protocol):
    """Pluggable async Machine runtime protocol implemented by OpenSOL & host plugins."""

    @property
    def backend_type(self) -> str:
        """Open backend identifier matching ``kaly_machines.backend_type``."""
        ...

    def capabilities(
        self,
        *,
        profile: MachineBackendProfile | None = None,
        ownership_mode: MachineOwnershipMode | None = None,
    ) -> MachineCapabilities:
        """Return static capability metadata for this backend without performing I/O."""
        ...

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        """Provision or attach a logical Machine and return a credential-free ``MachineHandle``."""
        ...

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        """Query factual backend-reported runtime state for ``handle``."""
        ...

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
        """Execute ``command`` inside the Machine with bounded output capture."""
        ...

    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Validate reachability and renew Layer-1 idle-sleep timers when supported."""
        ...

    async def destroy(self, handle: MachineHandle) -> None:
        """Idempotently destroy a ``managed`` physical Machine (never destroys ``attached``)."""
        ...


@runtime_checkable
class SnapshotBackend(Protocol):
    """Async protocol for archiving and restoring immutable portable archive snapshots."""

    async def create_snapshot(
        self,
        *,
        source_dir: str | Path,
        namespace: str,
        resource_group_id: str,
        machine_id: str | None = None,
        exclude_prefixes: Sequence[str] = (),
        labels: Mapping[str, str] | None = None,
    ) -> SnapshotMetadata:
        ...

    async def restore_snapshot(
        self,
        *,
        snapshot_ref: str,
        namespace: str,
        dest_dir: str | Path,
    ) -> None:
        ...


__all__ = [
    "ExecCapabilitiesProjection",
    "ExecResult",
    "FileEntry",
    "FilesCapabilitiesProjection",
    "FilesVia",
    "ForkFidelity",
    "ForkResult",
    "LogicalSnapshotResult",
    "MachineBackend",
    "MachineBackendProfile",
    "MachineCapabilities",
    "MachineConfigError",
    "MachineCreateSpec",
    "MachineError",
    "MachineHandle",
    "MachineInspectResult",
    "MachineLease",
    "MachineLostError",
    "MachineOwnershipMode",
    "MachineSource",
    "MachineSourceFromMachine",
    "MachineSourceFromSnapshot",
    "MachineUnavailableError",
    "MachineUnsupportedError",
    "RequestedForkFidelity",
    "SleepBehavior",
    "SnapshotBackend",
    "SnapshotError",
    "SnapshotMetadata",
    "VALID_FORK_FIDELITIES",
    "VALID_OWNERSHIP_MODES",
    "VALID_REQUESTED_FORK_FIDELITIES",
    "project_machine_capabilities",
    "project_sleep_behavior",
]
