"""Outbound SPI Protocols, errors, streaming chunks, and adapter bundle for Kaly.

Optional Python integration packages implement these structural ``Protocol``
interfaces and register a zero-arg factory under the ``kaly.integrations``
entry point group so Kaly selects an override via ``KALY_INTEGRATION``.
By default Kaly uses config-driven built-in adapters (``KALY_ADMISSION_URL``
and ``KALY_CALLBACK_URL``) with zero custom package required (D9).

All additions preserve backwards compatibility with existing structural
implementers and callers constructing ``AdmissionRequest`` or
``IntegrationAdapter`` with the original keyword/positional arguments.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, runtime_checkable

AdmissionPurpose = Literal["wake", "renew"]
TombstoneScopeType = Literal["namespace", "resource_group"]
ModelStreamChunkKind = Literal[
    "text_delta", "thinking_delta", "tool_call_delta", "usage", "done"
]


class AdmissionError(Exception):
    """Base error raised by ``AdmissionProvider.admit`` on authorization or upstream failure."""

    def __init__(
        self,
        status_code: int,
        reason: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status_code: int = status_code
        self.reason: str = reason
        self.details: dict[str, Any] = dict(details) if details is not None else {}


class AdmissionDeniedError(AdmissionError):
    """Permanent fail-closed admission denial (HTTP 401/403/404).

    Callers MUST NOT retry indefinitely; the worker records ``admission_denied``,
    drops pending inbox deliveries, and releases the Thread lease (LD-6).
    """

    def __init__(
        self,
        status_code: int = 403,
        reason: str = "admission_denied",
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, reason=reason, details=details)


class AdmissionTransientError(AdmissionError):
    """Retryable transient admission failure (HTTP 5xx, 429, or network timeout).

    Callers schedule bounded exponential backoff via ``next_wake_at``.
    """

    def __init__(
        self,
        status_code: int = 503,
        reason: str = "admission_unavailable",
        *,
        retry_after_seconds: float | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, reason=reason, details=details)
        self.retry_after_seconds: float | None = retry_after_seconds


@dataclass(frozen=True)
class AdmissionRequest:
    """Opaque runtime identifiers sent by kaly-worker on wake or lease renewal.

    Host-side config version release or pinning policies are resolved strictly
    inside the host's ``AdmissionProvider`` implementation rather than in Kaly.
    ``inline_runtime_config`` is optional and used by standalone deployments when
    a Thread carries non-secret inline configuration.
    """

    resource_group_id: str
    thread_id: str
    namespace: str = "default"
    profile_id: str | None = None
    last_config_hash: str | None = None
    purpose: AdmissionPurpose = "wake"
    inline_runtime_config: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class AdmissionResult:
    """Effective Turn execution config and ephemeral in-memory credentials (LD-6).

    Credentials remain strictly in Worker process memory and must never be
    persisted to Kaly PostgreSQL, Redis, or Machine filesystems/env.
    """

    config_hash: str
    runtime_config: Mapping[str, Any] = field(repr=False)
    ephemeral_credentials: Mapping[str, Any] = field(default_factory=dict, repr=False)
    expires_at_epoch: float | None = None
    snapshot_ref: str | None = None


@dataclass(frozen=True)
class ModelStreamChunk:
    """Normalized streaming delta emitted by a ``StreamingModelGateway``.

    Populated fields depend on ``kind``:
    - ``"text_delta"``: ``text`` carries the incremental assistant text delta;
      ``thought_signature`` may carry an optional provider-opaque signature
      attached to a Gemini text (or empty-text) part.
    - ``"thinking_delta"``: ``text`` carries the incremental reasoning/thinking
      delta; ``thought_signature`` carries optional provider-opaque reasoning
      signatures (e.g. Anthropic ``signature_delta`` or Gemini ``thoughtSignature``)
      that may be emitted alongside text or as a standalone signature-only chunk.
    - ``"tool_call_delta"``: ``tool_call_index`` identifies the tool slot;
      ``tool_call_id`` and ``tool_name`` are populated on call start (or when
      supplied by the provider), ``arguments_delta`` carries incremental JSON
      argument fragments, and ``thought_signature`` carries optional
      provider-opaque reasoning signatures (e.g. Gemini 3 ``thoughtSignature``)
      that must be echoed back with the ``functionCall`` on subsequent steps.
    - ``"usage"``: ``usage`` carries normalized ``{"input_tokens", "output_tokens",
      "total_tokens"}`` counts.
    - ``"done"``: terminal sentinel carrying optional ``finish_reason``.
    ``raw`` optionally holds the provider's decoded frame dictionary.
    """

    kind: ModelStreamChunkKind
    text: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str | None = None
    tool_call_index: int | None = None
    thought_signature: str | None = None
    usage: Mapping[str, Any] | None = None
    finish_reason: str | None = None
    raw: Mapping[str, Any] | None = None


@runtime_checkable
class AdmissionProvider(Protocol):
    """Outbound SPI authorizing wakes/renewals and minting ephemeral credentials (LD-6)."""

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        """Validate authorization and return Turn ``runtime_config`` plus in-memory credentials.

        Implementations MUST raise ``AdmissionDeniedError`` for permanent
        401/403/404 denials and ``AdmissionTransientError`` for retryable
        5xx/429/network failures, and MUST exclude secrets from ``runtime_config``.
        """
        ...


@runtime_checkable
class ModelGateway(Protocol):
    """Outbound SPI executing non-streaming LLM inference with ephemeral credentials."""

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Invoke the configured model provider and return a normalized response mapping.

        Implementations consume ephemeral credentials strictly from ``credentials``
        (never persisting them or mutating process environment) and return
        ``{"content", "thinking", "thought_signature", "tool_calls", "usage",
        "finish_reason", "raw"}`` (where ``"thinking"`` and ``"thought_signature"``
        are optional ``str | None`` reasoning metadata when emitted by the provider).
        """
        ...


@runtime_checkable
class StreamingModelGateway(ModelGateway, Protocol):
    """Extended ``ModelGateway`` SPI supporting incremental normalized streaming."""

    def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        """Stream provider deltas as ``ModelStreamChunk`` items terminating with ``kind="done"``."""
        ...


@runtime_checkable
class ArtifactStore(Protocol):
    """Outbound SPI managing immutable cross-Machine blobs scoped by ``namespace`` and RG."""

    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        """Allocate an immutable ``artifact_uri`` and return a short-lived upload URL descriptor."""
        ...

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        """Issue a short-lived download URL for ``artifact_uri`` strictly within ``namespace``.

        Raises ``FileNotFoundError`` if the artifact does not exist in ``namespace``.
        """
        ...

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        """Physically delete all stored blobs belonging to a Stage 3 tombstone scope."""
        ...


@runtime_checkable
class ActorCallbackSink(Protocol):
    """Outbound SPI delivering asynchronous terminal/handoff callbacks to external orchestrators."""

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        """Dispatch an actor lifecycle event without blocking the caller's Thread lease."""
        ...


@runtime_checkable
class TelemetrySink(Protocol):
    """Outbound SPI recording sanitized usage metrics and execution telemetry."""

    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        """Record sanitized token, Machine, and runtime usage metrics."""
        ...


@dataclass(frozen=True)
class IntegrationAdapter:
    """Complete bundle of the 5 Outbound SPI implementations loaded at startup.

    ``host_asgi_app`` is the single canonical optional ASGI mount for reverse-H2
    ``/host/*`` routes (disabled / ``404`` by default for least privilege).
    """

    name: str
    admission: AdmissionProvider
    model_gateway: ModelGateway
    artifact_store: ArtifactStore
    actor_callbacks: ActorCallbackSink
    telemetry: TelemetrySink
    host_asgi_app: Any | None = None


def register_host_asgi(adapter: IntegrationAdapter, app: Any) -> IntegrationAdapter:
    """Return a copy of ``adapter`` with ``app`` mounted as the ``/host/*`` ASGI hook."""
    return replace(adapter, host_asgi_app=app)


__all__ = [
    "ActorCallbackSink",
    "AdmissionDeniedError",
    "AdmissionError",
    "AdmissionProvider",
    "AdmissionPurpose",
    "AdmissionRequest",
    "AdmissionResult",
    "AdmissionTransientError",
    "ArtifactStore",
    "IntegrationAdapter",
    "ModelGateway",
    "ModelStreamChunk",
    "ModelStreamChunkKind",
    "StreamingModelGateway",
    "TelemetrySink",
    "TombstoneScopeType",
    "register_host_asgi",
]
