"""Built-in reference StandaloneAdapter skeleton (VOLTAGENT_INTEGRATION=standalone)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .protocols import (
    ActorCallbackSink,
    AdmissionProvider,
    AdmissionRequest,
    AdmissionResult,
    ArtifactStore,
    IntegrationAdapter,
    ModelGateway,
    TelemetrySink,
    TombstoneScopeType,
)


class _UnconfiguredAdmissionProvider(AdmissionProvider):
    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        raise NotImplementedError("Standalone FileAdmissionProvider is not yet implemented")


class _UnconfiguredModelGateway(ModelGateway):
    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        raise NotImplementedError("Standalone DirectModelGateway is not yet implemented")


class _UnconfiguredArtifactStore(ArtifactStore):
    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        raise NotImplementedError("Standalone ArtifactStore is not yet implemented")

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        raise NotImplementedError("Standalone ArtifactStore is not yet implemented")

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        raise NotImplementedError("Standalone ArtifactStore is not yet implemented")


class _NoopActorCallbackSink(ActorCallbackSink):
    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        return None


class _NoopTelemetrySink(TelemetrySink):
    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        return None


def build_adapter() -> IntegrationAdapter:
    """Build VoltAgent's built-in standalone integration bundle."""
    return IntegrationAdapter(
        name="standalone",
        admission=_UnconfiguredAdmissionProvider(),
        model_gateway=_UnconfiguredModelGateway(),
        artifact_store=_UnconfiguredArtifactStore(),
        actor_callbacks=_NoopActorCallbackSink(),
        telemetry=_NoopTelemetrySink(),
    )
