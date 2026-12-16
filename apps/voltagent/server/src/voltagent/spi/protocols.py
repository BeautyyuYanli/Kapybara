"""Outbound SPI Protocols and adapter bundle for VoltAgent.

External integration packages implement these structural Protocols and register
a factory under the "voltagent.integrations" entry point group so VoltAgent can
select an integration purely via startup configuration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

AdmissionPurpose = Literal["wake", "approved_action", "renew"]
TombstoneScopeType = Literal["namespace", "resource_group"]


@dataclass(frozen=True)
class AdmissionRequest:
    """Opaque runtime identifiers sent by voltagent-worker on wake, action, or renewal.

    Host-side config version release or pinning policies are resolved strictly
    inside the host's AdmissionProvider implementation rather than in VoltAgent.
    """

    resource_group_id: str
    thread_id: str
    namespace: str = "default"
    profile_id: str | None = None
    last_config_hash: str | None = None
    purpose: AdmissionPurpose = "wake"


@dataclass(frozen=True)
class AdmissionResult:
    """Effective Turn execution config and ephemeral in-memory credentials (LD-6).

    Credentials remain strictly in Worker process memory and must never be
    persisted to VoltAgent PostgreSQL, Redis, or Machine filesystems/env.
    """

    config_hash: str
    runtime_config: Mapping[str, Any]
    ephemeral_credentials: Mapping[str, Any] = field(default_factory=dict, repr=False)
    expires_at_epoch: float | None = None
    snapshot_ref: str | None = None


@runtime_checkable
class AdmissionProvider(Protocol):
    async def admit(self, request: AdmissionRequest) -> AdmissionResult: ...


@runtime_checkable
class ModelGateway(Protocol):
    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ArtifactStore(Protocol):
    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]: ...

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str: ...

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None: ...


@runtime_checkable
class ActorCallbackSink(Protocol):
    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None: ...


@runtime_checkable
class TelemetrySink(Protocol):
    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None: ...


@dataclass(frozen=True)
class IntegrationAdapter:
    """Complete bundle of the 5 Outbound SPI implementations loaded at startup."""

    name: str
    admission: AdmissionProvider
    model_gateway: ModelGateway
    artifact_store: ArtifactStore
    actor_callbacks: ActorCallbackSink
    telemetry: TelemetrySink
