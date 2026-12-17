"""Stateless Redis RPC dispatcher bridging ``kaly-gateway`` to Worker Machine backends.

Per Design 01 §1 (LD-5), ``MODE=gateway`` processes hold zero Machine backend
network credentials and Workers expose zero inbound listening ports. Direct
Machine control-plane operations (``create``, ``exec``, ``files/*``,
``keep-awake``, ``snapshots``, ``retire``) therefore dispatch over Redis lists:

Wire protocol & Worker reply contract:
- **Request queue**: ``MACHINE_RPC_REQUEST_QUEUE = "kaly:machine_rpc:requests"``.
  Gateway pushes a JSON ``MachineRpcRequest`` via ``RPUSH``; Workers consume
  via ``BLPOP``.
- **Reply list**: ``machine_rpc_reply_key(request_id)``
  (``kaly:machine_rpc:reply:<request_id>``). The handling Worker MUST
  ``RPUSH`` a single JSON ``MachineRpcResponse`` and set a short ``EXPIRE``
  (e.g. 30–60s) so orphaned replies expire if the Gateway timed out. Gateway
  awaits via ``BLPOP`` up to ``timeout_seconds`` (for ``exec_machine``, extended
  to ``max(default_timeout_seconds, timeout_seconds + 5.0)`` so command
  timeouts return structured Worker results instead of premature ``504``).
- **Method result keys**:
  - ``create_machine``: MUST return ``{"machine_ref": str}``; optional
    ``machine_id: str``, ``ownership_mode: str``, ``base_snapshot_id: str | None``,
    ``awake_until: str | None`` (ISO-8601), ``capabilities: dict``.
  - ``fork_machine``: MUST return ``{"machine_ref": str, "actual_fidelity": str}``;
    optional ``machine_id: str``, ``parent_machine_id: str``, ``awake_until: str | None``,
    ``capabilities: dict``.
  - ``exec_machine``: returns command result dict (e.g. ``exit_code``,
    ``stdout``, ``stderr``, ``timed_out``, ``truncated``); optional ``awake_until: str | None``.
  - ``keep_awake``: returns ``{"supported": bool}``; optional
    ``awake_until: str | None`` when supported.
  - ``upload_file``: Gateway sends ``content_b64`` (bounded by
    ``max_binary_bytes``, default 16 MiB -> ``413 payload_too_large``); Worker
    returns a JSON metadata dict.
  - ``download_file``: Worker MUST return ``{"content_b64": str}`` plus
    optional ``content_type: str | None`` and ``content_disposition: str | None``;
    ``RedisMachineCommandDispatcher`` validates base64, enforces
    ``max_binary_bytes`` (``413``), and returns decoded ``{"content": bytes,
    "content_type": ..., "content_disposition": ...}``.
  - ``list_files``, ``read_file``, ``write_file``, ``create_snapshot``,
    ``delete_snapshot``, ``retire_machine``, ``detach_machine``,
    ``process_operation``, ``list_backends``: return method-specific JSON dicts.
"""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from kaly.storage.ids import new_id
from kaly.storage.redis import RedisClient

from .errors import GatewayHTTPError

logger = logging.getLogger(__name__)

MACHINE_RPC_REQUEST_QUEUE = "kaly:machine_rpc:requests"
_DEFAULT_MAX_BINARY_BYTES = 16 * 1024 * 1024  # 16 MiB

MachineRpcMethod = Literal[
    "create_machine",
    "fork_machine",
    "exec_machine",
    "list_files",
    "read_file",
    "write_file",
    "upload_file",
    "download_file",
    "keep_awake",
    "create_snapshot",
    "delete_snapshot",
    "retire_machine",
    "detach_machine",
    "process_operation",
    "list_backends",
]


def machine_rpc_reply_key(request_id: str) -> str:
    """Return the per-request Redis list key used to deliver a Worker RPC reply."""
    return f"kaly:machine_rpc:reply:{request_id}"


class MachineRpcError(BaseModel):
    """Structured error returned by a Worker inside ``MachineRpcResponse``."""

    model_config = ConfigDict(frozen=True)

    status_code: int = 500
    code: str = "machine_rpc_error"
    message: str = "Machine RPC failed"
    details: dict[str, Any] = Field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a wire-safe dictionary (omitting empty ``details``)."""
        data: dict[str, Any] = {
            "status_code": self.status_code,
            "code": self.code,
            "message": self.message,
        }
        if self.details:
            data["details"] = dict(self.details)
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MachineRpcError:
        """Validate and deserialize a ``MachineRpcError`` from a mapping."""
        return cls.model_validate(dict(raw))


class MachineRpcRequest(BaseModel):
    """Wire envelope pushed onto ``MACHINE_RPC_REQUEST_QUEUE`` by the Gateway."""

    model_config = ConfigDict(frozen=True)

    request_id: str
    method: MachineRpcMethod
    payload: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float = 30.0
    created_at_epoch: float = Field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a JSON-compatible dictionary."""
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        """Serialize to compact JSON text for Redis list transport."""
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str | bytes) -> MachineRpcRequest:
        """Parse and validate a ``MachineRpcRequest`` from raw Redis list payload."""
        return cls.model_validate_json(raw)


class MachineRpcResponse(BaseModel):
    """Wire envelope returned by a Worker on ``machine_rpc_reply_key(request_id)``."""

    model_config = ConfigDict(frozen=True)

    request_id: str
    ok: bool
    result: dict[str, Any] | None = None
    error: MachineRpcError | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a JSON-compatible dictionary."""
        return {
            "request_id": self.request_id,
            "ok": self.ok,
            "result": dict(self.result) if self.result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
        }

    def to_json(self) -> str:
        """Serialize to compact JSON text for Redis list transport."""
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str | bytes) -> MachineRpcResponse:
        """Parse and validate a ``MachineRpcResponse`` from raw Redis list payload."""
        return cls.model_validate_json(raw)


@runtime_checkable
class MachineCommandDispatcher(Protocol):
    """Async command-dispatch contract for Gateway Direct Machine API routes."""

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
        """Provision or attach a backend Machine; MUST return ``{"machine_ref": str, ...}``."""
        ...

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
        """Live-fork ``source_machine_ref`` into a new mutable Machine."""
        ...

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
        """Run ``cmd`` on an active Machine; returns output plus optional ``awake_until``."""
        ...

    async def list_files(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
        path: str = ".",
    ) -> dict[str, Any]:
        """List directory entries at ``path`` inside the Machine."""
        ...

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
        """Read text file contents (optionally sliced by ``offset``/``limit``) from the Machine."""
        ...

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
        """Write text ``content`` to ``path`` inside the Machine."""
        ...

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
        """Upload binary ``content`` to ``path`` (``max_binary_bytes`` overflow -> ``413``)."""
        ...

    async def download_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        """Download binary bytes from ``path`` as ``{"content": bytes, "content_type", ...}``."""
        ...

    async def keep_awake(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        duration_seconds: int,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        """Request bounded keep-awake (``0`` cancels); returns ``{"supported", "awake_until"?}``."""
        ...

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
        """Capture an immutable logical snapshot fork point from ``machine_ref``."""
        ...

    async def delete_snapshot(
        self,
        *,
        snapshot_id: str,
        snapshot_ref: str | None = None,
        backend_type: str | None = None,
        namespace: str | None = None,
        resource_group_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete an existing snapshot backing artifact/point by ``snapshot_id``."""
        ...

    async def retire_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently request physical destruction of a ``managed`` ``machine_ref``."""
        ...

    async def detach_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
    ) -> dict[str, Any]:
        """Release local bindings for an ``attached`` Machine without destroying external host."""
        ...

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
        """Execute a capability-gated OpenSOL Layer-3 ProcessManager/Terminal operation."""
        ...

    async def list_backends(self) -> dict[str, Any]:
        """Return available OpenSOL + custom backend descriptors."""
        ...


class RedisMachineCommandDispatcher:
    """Stateless ``MachineCommandDispatcher`` using Redis ``RPUSH`` / ``BLPOP`` RPC.

    Propagates structured Worker errors verbatim via ``GatewayHTTPError``, maps
    reply timeouts to HTTP ``504 machine_rpc_timeout``, and bounds binary upload
    and download payloads to ``max_binary_bytes`` (HTTP ``413`` on overflow).
    """

    def __init__(
        self,
        redis: RedisClient,
        *,
        request_queue: str = MACHINE_RPC_REQUEST_QUEUE,
        default_timeout_seconds: float = 30.0,
        max_binary_bytes: int = _DEFAULT_MAX_BINARY_BYTES,
    ) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be > 0")
        if max_binary_bytes < 1:
            raise ValueError("max_binary_bytes must be >= 1")
        self._redis = redis
        self._request_queue = request_queue
        self._default_timeout_seconds = default_timeout_seconds
        self._max_binary_bytes = max_binary_bytes

    async def _call(
        self,
        method: MachineRpcMethod,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None and timeout_seconds > 0
            else self._default_timeout_seconds
        )
        request_id = new_id("mrpc")
        reply_key = machine_rpc_reply_key(request_id)
        req = MachineRpcRequest(
            request_id=request_id,
            method=method,
            payload=dict(payload),
            timeout_seconds=effective_timeout,
        )

        try:
            # redis-py stubs mark list commands sync/async union; await at runtime.
            await self._redis.raw.rpush(self._request_queue, req.to_json())  # type: ignore[misc]
            reply = await self._redis.raw.blpop([reply_key], timeout=effective_timeout)  # type: ignore[misc]
        except Exception as exc:
            raise GatewayHTTPError(
                503,
                "machine_rpc_transport_error",
                f"Failed to dispatch machine RPC '{method}': {exc}",
                details={"method": method, "request_id": request_id},
            ) from exc

        if reply is None:
            try:
                await self._redis.raw.delete(reply_key)
            except Exception:
                logger.debug("Failed to clean up timed-out reply key %s", reply_key)
            raise GatewayHTTPError(
                504,
                "machine_rpc_timeout",
                f"Machine RPC '{method}' timed out after {effective_timeout:.2f}s",
                details={"method": method, "request_id": request_id},
            )

        _, raw_reply = reply
        try:
            response = MachineRpcResponse.from_json(raw_reply)
        except Exception as exc:
            raise GatewayHTTPError(
                502,
                "machine_rpc_invalid_response",
                f"Malformed worker reply for machine RPC '{method}': {exc}",
                details={"method": method, "request_id": request_id},
            ) from exc

        if not response.ok:
            err = response.error
            if err is not None:
                raise GatewayHTTPError(
                    status_code=err.status_code,
                    code=err.code,
                    message=err.message,
                    details=err.details,
                )
            raise GatewayHTTPError(
                502,
                "machine_rpc_failed",
                f"Worker returned failure without error details for '{method}'",
                details={"method": method, "request_id": request_id},
            )

        return dict(response.result or {})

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
        return await self._call(
            "create_machine",
            {
                "resource_group_id": resource_group_id,
                "namespace": namespace,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "source": dict(source) if source is not None else None,
                "resolved_source": dict(resolved_source) if resolved_source is not None else None,
                "access_mode": access_mode,
                "keep_awake_seconds": keep_awake_seconds,
                "options": dict(options) if options is not None else {},
            },
        )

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
        return await self._call(
            "fork_machine",
            {
                "source_machine_id": source_machine_id,
                "source_machine_ref": source_machine_ref,
                "source_backend_type": source_backend_type,
                "source_ownership_mode": source_ownership_mode,
                "target_resource_group_id": target_resource_group_id,
                "target_namespace": target_namespace,
                "fidelity": fidelity,
                "keep_awake_seconds": keep_awake_seconds,
                "target_machine_id": target_machine_id,
            },
        )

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
        rpc_timeout = (
            max(self._default_timeout_seconds, timeout_seconds + 5.0)
            if timeout_seconds is not None and timeout_seconds > 0
            else self._default_timeout_seconds
        )
        return await self._call(
            "exec_machine",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "cmd": cmd,
                "cwd": cwd,
                "env": dict(env) if env is not None else None,
                "timeout_seconds": timeout_seconds,
                "keep_awake_seconds": keep_awake_seconds,
            },
            timeout_seconds=rpc_timeout,
        )

    async def list_files(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
        path: str = ".",
    ) -> dict[str, Any]:
        return await self._call(
            "list_files",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "path": path,
            },
        )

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
        return await self._call(
            "read_file",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "path": path,
                "offset": offset,
                "limit": limit,
            },
        )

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
        return await self._call(
            "write_file",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "path": path,
                "content": content,
                "create_dirs": create_dirs,
            },
        )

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
        if len(content) > self._max_binary_bytes:
            raise GatewayHTTPError(
                413,
                "payload_too_large",
                f"Upload exceeds max_binary_bytes ({self._max_binary_bytes} bytes)",
                details={"size": len(content), "max_binary_bytes": self._max_binary_bytes},
            )
        return await self._call(
            "upload_file",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "path": path,
                "content_b64": base64.b64encode(content).decode("ascii"),
                "content_type": content_type,
                "content_disposition": content_disposition,
            },
        )

    async def download_file(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        path: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        result = await self._call(
            "download_file",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "path": path,
            },
        )
        raw_b64 = result.get("content_b64")
        if not isinstance(raw_b64, str):
            raise GatewayHTTPError(
                502,
                "machine_rpc_invalid_response",
                "Worker download_file reply is missing base64 content_b64",
            )
        try:
            raw_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except ValueError as exc:
            raise GatewayHTTPError(
                502,
                "machine_rpc_invalid_response",
                f"Worker download_file reply has invalid base64 content: {exc}",
            ) from exc
        if len(raw_bytes) > self._max_binary_bytes:
            raise GatewayHTTPError(
                413,
                "payload_too_large",
                f"Download exceeds max_binary_bytes ({self._max_binary_bytes} bytes)",
                details={"size": len(raw_bytes), "max_binary_bytes": self._max_binary_bytes},
            )
        return {
            "content": raw_bytes,
            "content_type": result.get("content_type"),
            "content_disposition": result.get("content_disposition"),
        }

    async def keep_awake(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        duration_seconds: int,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            "keep_awake",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "duration_seconds": duration_seconds,
            },
        )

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
        return await self._call(
            "create_snapshot",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "fidelity": fidelity,
                "label": label,
                "metadata": dict(metadata) if metadata is not None else {},
            },
        )

    async def delete_snapshot(
        self,
        *,
        snapshot_id: str,
        snapshot_ref: str | None = None,
        backend_type: str | None = None,
        namespace: str | None = None,
        resource_group_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            "delete_snapshot",
            {
                "snapshot_id": snapshot_id,
                "snapshot_ref": snapshot_ref,
                "backend_type": backend_type,
                "namespace": namespace,
                "resource_group_id": resource_group_id,
            },
        )

    async def retire_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
        ownership_mode: str | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            "retire_machine",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
            },
        )

    async def detach_machine(
        self,
        *,
        machine_id: str,
        machine_ref: str,
        backend_type: str,
    ) -> dict[str, Any]:
        return await self._call(
            "detach_machine",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
            },
        )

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
        return await self._call(
            "process_operation",
            {
                "machine_id": machine_id,
                "machine_ref": machine_ref,
                "backend_type": backend_type,
                "ownership_mode": ownership_mode,
                "action": action,
                "params": dict(params) if params is not None else {},
            },
        )

    async def list_backends(self) -> dict[str, Any]:
        return await self._call("list_backends", {}, timeout_seconds=2.0)


class UnconfiguredMachineCommandDispatcher:
    """Fallback ``MachineCommandDispatcher`` raising HTTP ``503`` when no Worker RPC is wired."""

    def _unavailable(self, method: str) -> GatewayHTTPError:
        return GatewayHTTPError(
            503,
            "machine_worker_unavailable",
            f"Machine command '{method}' requires a configured MachineCommandDispatcher",
            details={"method": method},
        )

    async def create_machine(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("create_machine")

    async def fork_machine(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("fork_machine")

    async def exec_machine(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("exec_machine")

    async def list_files(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("list_files")

    async def read_file(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("read_file")

    async def write_file(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("write_file")

    async def upload_file(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("upload_file")

    async def download_file(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("download_file")

    async def keep_awake(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("keep_awake")

    async def create_snapshot(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("create_snapshot")

    async def delete_snapshot(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("delete_snapshot")

    async def retire_machine(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("retire_machine")

    async def detach_machine(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("detach_machine")

    async def process_operation(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("process_operation")

    async def list_backends(self, **_kwargs: Any) -> dict[str, Any]:
        raise self._unavailable("list_backends")


__all__ = [
    "MACHINE_RPC_REQUEST_QUEUE",
    "MachineCommandDispatcher",
    "MachineRpcError",
    "MachineRpcMethod",
    "MachineRpcRequest",
    "MachineRpcResponse",
    "RedisMachineCommandDispatcher",
    "UnconfiguredMachineCommandDispatcher",
    "machine_rpc_reply_key",
]
