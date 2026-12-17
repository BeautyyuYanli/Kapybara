"""Core MachineBackend contracts, error hierarchy, capabilities, and data models.

Defines the host-agnostic VoltAgent logical Machine abstraction (Design 04 §2,
Design 07 §2):
- Credential-free ``MachineHandle`` serialized to deterministic v1 ``machine_ref`` JSON.
- Ephemeral in-memory ``MachineBackendProfile`` carrying provider credentials and
  transport configuration (redacted from ``repr``; never persisted to DB).
- Static ``SleepBehavior`` capability projection (``never | ephemeral | hibernate_on_idle``)
  without fake runtime sleep detection (LD-7).
- Honest error separation between ``MachineLostError`` (unrecoverable disappearance)
  and ``MachineUnavailableError`` (transient connectivity/ops failure).
- Structural ``MachineBackend`` and ``SnapshotBackend`` async protocols.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, get_args, runtime_checkable

from voltagent.spi.plumbing import is_sensitive_key

# ---------------------------------------------------------------------------
# Literals & Capability Projection
# ---------------------------------------------------------------------------

SleepBehavior = Literal["never", "ephemeral", "hibernate_on_idle"]

TransportDialMode = Literal[
    "none",
    "local_uds",
    "docker_net",
    "e2b_port",
    "openshell_expose",
    "k8s_service",
    "ssh_forward",
]

OpenSolBackendKind = Literal[
    "local",
    "docker",
    "e2b",
    "openshell",
    "agent-sandbox",
    "ssh",
]

VALID_OPENSOL_BACKEND_KINDS: frozenset[str] = frozenset(get_args(OpenSolBackendKind))


def project_sleep_behavior(stop_capabilities: Mapping[str, Any] | None) -> SleepBehavior:
    """Project OpenSOL ``SandboxCapabilities["stop"]`` onto VoltAgent ``SleepBehavior``.

    Mapping (Proposal §2.2 / LD-7):
    - ``stop is None`` -> ``"never"`` (always-on backends such as ``local``, ``ssh``)
    - ``stop["preserves_memory"] is True`` -> ``"hibernate_on_idle"`` (e.g. ``e2b``)
    - ``stop["preserves_memory"] is False`` -> ``"ephemeral"`` (e.g. ``docker``,
      ``openshell``, ``agent-sandbox``)
    """
    if stop_capabilities is None:
        return "never"
    if bool(stop_capabilities.get("preserves_memory")):
        return "hibernate_on_idle"
    return "ephemeral"


# ---------------------------------------------------------------------------
# Typed Error Hierarchy
# ---------------------------------------------------------------------------


class MachineError(Exception):
    """Base error for VoltAgent Machine runtime, snapshot, and transportd operations."""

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
    """Unrecoverable disappearance of a physical Machine instance (LD-7).

    Raised when an underlying instance is unilaterally purged/missing
    (``NotFoundError``) or enters a terminal dead state (``failed``,
    ``completed``). Callers must NEVER silently recreate a blank machine.
    """

    default_code: ClassVar[str] = "machine_lost"


class MachineUnavailableError(MachineError):
    """Transient connectivity, timeout, permission, conflict, or startup failure.

    Must never be misclassified as ``MachineLostError``.
    """

    default_code: ClassVar[str] = "machine_unavailable"


class MachineConfigError(MachineError):
    """Invalid backend configuration, unsupported dial mode, or malformed machine ref."""

    default_code: ClassVar[str] = "machine_config_error"


class SnapshotError(MachineError):
    """Snapshot archive/restore failure, traversal rejection, or blob transfer error."""

    default_code: ClassVar[str] = "snapshot_error"


class TransportdError(MachineError):
    """HTTP error returned by the Machine-side transportd control plane."""

    default_code: ClassVar[str] = "transportd_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str = "transportd_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)
        self.status_code: int = status_code


# ---------------------------------------------------------------------------
# Capabilities & Core Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MachineBackendCapabilities:
    """Static capability declaration for a ``MachineBackend`` (zero I/O)."""

    backend_type: str
    sleep_behavior: SleepBehavior
    supported_dial_modes: tuple[TransportDialMode, ...]
    supports_native_snapshot: bool = False
    supports_keep_awake: bool = True
    native_idle_ttl: bool = False
    default_idle_sleep_seconds: int | None = None
    max_keep_awake_seconds: int = 3600


@dataclass(frozen=True)
class MachineBackendProfile:
    """Ephemeral in-memory provider configuration and transport settings (LD-6).

    Resolved in Worker memory (e.g. via ``AdmissionProvider``) and NEVER persisted
    to VoltAgent PostgreSQL or Redis. Credential-bearing fields are excluded from
    ``repr``.

    VoltAgent-only ``backend_config`` helper keys (filtered before constructing
    OpenSOL ``*Config`` objects):
    - ``control_host`` (``docker_net``): container IP or full ``http(s)://`` URL.
    - ``control_tls`` (``k8s_service``): use ``https://`` when truthy.
    - ``exposed_endpoint`` (``openshell_expose``): exposed host or ``https://`` URL.
    - ``forward_bind_host`` / ``forward_local_port`` (``ssh_forward``): local tunnel target.
    - ``sandboxd_config`` (``agent-sandbox``): mapping passed to ``opensol.SandboxdConfig``.
    - ``e2b_access_token`` (``e2b_port``): forwarded as ``e2b-traffic-access-token`` header.

    Dial-mode and Linux Landlock operational rules:
    - ``local_uds``: ``control_port=0`` allocates a collision-free ephemeral loopback
      port; a non-zero port is verified free before spawn. ``control_token`` is
      auto-generated if omitted. Remote dial modes require a non-empty ``control_token``.
    - Production Linux Landlock deployments MUST place ``local_root`` / runtime dirs
      and ``oar_sessions_root`` outside ``/tmp`` AND strictly outside ``$HOME`` so
      sibling Thread token/session isolation holds.
    """

    profile_id: str
    backend: OpenSolBackendKind
    backend_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
    default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    transport_dial_mode: TransportDialMode = "none"
    control_port: int = 8780
    control_token: str | None = field(default=None, repr=False)
    files_mode: Literal["rw", "ro"] = "rw"
    local_root: str | None = None
    oar_sessions_root: str | None = None
    transportd_binary: str = "voltagent-transportd"
    transportd_args: tuple[str, ...] = ()
    oar_runner_cmd: str = "voltagent-oar-runner"
    oar_landlock: bool = True
    readiness_timeout_seconds: float = 30.0
    max_keep_awake_seconds: int = 3600


@dataclass(frozen=True)
class MachineCreateSpec:
    """Creation identity and optional per-create overrides for ``MachineBackend.create``.

    ``snapshot_ref`` records the intended initial snapshot seed URI. Because
    ``OpenSolMachineBackend`` has no native snapshot support
    (``supports_native_snapshot=False``), callers/orchestrators restore portable
    snapshots via ``SnapshotBackend.restore_snapshot(...)`` after ``create()``.
    """

    machine_id: str
    namespace: str
    resource_group_id: str
    backend_type: str
    profile: MachineBackendProfile | None = None
    sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    snapshot_ref: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MachineHandle:
    """Credential-free logical Machine handle matching Design 07 §2.1 ``machine_ref`` v1."""

    machine_id: str
    backend_type: str
    namespace: str
    resource_group_id: str
    profile_id: str | None = None
    sandbox_id: str | None = None
    local_layout: Mapping[str, str] | None = None
    connection_endpoint: str | None = None

    def to_machine_ref(self) -> str:
        """Serialize to deterministic, credential-free v1 JSON for ``voltagent_machines``."""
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
            "profile_id": self.profile_id,
            "sandbox_ref": sandbox_ref,
            "local_layout": layout_dict,
            "connection_endpoint": self.connection_endpoint,
        }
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
    ) -> MachineHandle:
        """Deserialize a v1 ``machine_ref`` JSON string back into a ``MachineHandle``.

        Raises ``MachineConfigError`` if the payload is malformed, unsupported, or
        mismatched with ``backend_type``.
        """
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise MachineConfigError(f"Malformed machine_ref JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise MachineConfigError("machine_ref must decode to a JSON object")
        version = data.get("v")
        if version != 1:
            raise MachineConfigError(f"Unsupported machine_ref version: {version!r}")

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

        return cls(
            machine_id=machine_id,
            backend_type=backend_type,
            namespace=namespace,
            resource_group_id=resource_group_id,
            profile_id=profile_id,
            sandbox_id=sandbox_id,
            local_layout=local_layout,
            connection_endpoint=connection_endpoint,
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
    """Directory entry returned by ``voltagent-transportd`` ``GET /v1/files/list``."""

    name: str
    path: str
    is_dir: bool
    size: int
    mode: str
    mod_time: str


@dataclass(frozen=True)
class ControlEndpoint:
    """Worker-side Forward Control Plane endpoint for dialing ``voltagent-transportd``."""

    control_url: str
    control_token: str = field(repr=False)
    dial_mode: TransportDialMode
    proxy_uds: str | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    host_override: str | None = None

    def tunnel_stream_ws_url(self, tunnel_id: str) -> str:
        """Derive ``ws(s)://.../v1/tunnels/{tunnel_id}/stream`` from ``control_url``."""
        if not tunnel_id or "/" in tunnel_id or "\\" in tunnel_id:
            raise MachineConfigError(f"Invalid tunnel_id: {tunnel_id!r}")
        parsed = urllib.parse.urlparse(self.control_url)
        if parsed.scheme == "http":
            ws_scheme = "ws"
        elif parsed.scheme == "https":
            ws_scheme = "wss"
        else:
            raise MachineConfigError(
                f"Unsupported control_url scheme '{parsed.scheme}'; expected http or https"
            )
        base_path = parsed.path.rstrip("/")
        encoded_id = urllib.parse.quote(tunnel_id, safe="")
        stream_path = f"{base_path}/v1/tunnels/{encoded_id}/stream"
        return urllib.parse.urlunparse((ws_scheme, parsed.netloc, stream_path, "", "", ""))


@dataclass(frozen=True)
class SnapshotMetadata:
    """Immutable metadata returned after creating a portable Machine snapshot."""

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


# ---------------------------------------------------------------------------
# Async Protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class MachineBackend(Protocol):
    """Pluggable async Machine runtime protocol implemented by OpenSOL & host plugins."""

    @property
    def backend_type(self) -> str:
        """Stable backend identifier matching ``voltagent_machines.backend_type``."""
        ...

    def capabilities(self) -> MachineBackendCapabilities:
        """Return static capability metadata for this backend without performing I/O."""
        ...

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        """Provision a new logical Machine and return a credential-free ``MachineHandle``.

        Raises ``MachineConfigError`` on invalid config/spec and
        ``MachineUnavailableError`` on transient startup/provider failure.
        """
        ...

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        """Query factual backend-reported runtime state for ``handle``.

        Raises ``MachineLostError`` when the instance has permanently disappeared
        or entered a terminal state (``failed``/``completed``), and
        ``MachineUnavailableError`` on transient connectivity/permission errors.
        """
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
        """Execute ``command`` inside the Machine with bounded output capture.

        Transparently starts stopped lifecycle sandboxes. Returns ``ExecResult``
        with ``timed_out=True`` when ``timeout_seconds`` elapses; raises
        ``MachineLostError`` if the instance is gone or ``MachineUnavailableError``
        on transient failures.
        """
        ...

    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Validate reachability and renew native idle-sleep timers when supported.

        Raises ``MachineLostError`` if disappeared or ``MachineUnavailableError``
        on transient errors.
        """
        ...

    async def get_control_endpoint(
        self,
        handle: MachineHandle,
        *,
        dial_mode: TransportDialMode | None = None,
    ) -> ControlEndpoint:
        """Resolve (or lazily bootstrap) the Tier 2 ``voltagent-transportd`` endpoint.

        Raises ``MachineConfigError`` if ``dial_mode`` is ``"none"``, unsupported,
        or missing required endpoint/token configuration, and
        ``MachineUnavailableError`` if bootstrap/health verification fails.
        """
        ...

    async def destroy(self, handle: MachineHandle) -> None:
        """Idempotently destroy the physical Machine and stop any local helper daemons.

        Already-deleted targets succeed without error; raises
        ``MachineUnavailableError`` if deletion fails transiently.
        """
        ...


@runtime_checkable
class SnapshotBackend(Protocol):
    """Async protocol for archiving and restoring immutable portable Machine snapshots."""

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
        """Archive ``source_dir`` (excluding private harness/tunnel state) and persist it.

        Raises ``SnapshotError`` on missing source directory, archive failure, or
        blob storage upload error.
        """
        ...

    async def restore_snapshot(
        self,
        *,
        snapshot_ref: str,
        namespace: str,
        dest_dir: str | Path,
    ) -> None:
        """Fetch ``snapshot_ref`` within ``namespace`` and safely extract into ``dest_dir``.

        Raises ``SnapshotError`` (``code="snapshot_not_found"`` when absent in
        ``namespace``) on transfer failure, decompression limit breach, or any
        path-traversal / symlink-escape violation without writing escaped files.
        """
        ...


__all__ = [
    "ControlEndpoint",
    "ExecResult",
    "FileEntry",
    "MachineBackend",
    "MachineBackendCapabilities",
    "MachineBackendProfile",
    "MachineConfigError",
    "MachineCreateSpec",
    "MachineError",
    "MachineHandle",
    "MachineInspectResult",
    "MachineLostError",
    "MachineUnavailableError",
    "OpenSolBackendKind",
    "SleepBehavior",
    "SnapshotBackend",
    "SnapshotError",
    "SnapshotMetadata",
    "TransportDialMode",
    "TransportdError",
    "VALID_OPENSOL_BACKEND_KINDS",
    "project_sleep_behavior",
]
