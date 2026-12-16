"""Entry point factory assembling Kapy's VoltAgent Outbound SPI IntegrationAdapter."""

from __future__ import annotations

from voltagent.spi import IntegrationAdapter

from .admission import KapyAdmissionProvider
from .artifact_store import KapyArtifactStore
from .callbacks import KapyActorCallbackSink
from .config import KapyIntegrationSettings
from .model_gateway import KapyModelGateway
from .telemetry import KapyTelemetrySink


def build_adapter(settings: KapyIntegrationSettings | None = None) -> IntegrationAdapter:
    """Build the IntegrationAdapter registered under voltagent.integrations ('kapy')."""
    resolved = settings or KapyIntegrationSettings()
    return IntegrationAdapter(
        name="kapy",
        admission=KapyAdmissionProvider(resolved),
        model_gateway=KapyModelGateway(),
        artifact_store=KapyArtifactStore(resolved),
        actor_callbacks=KapyActorCallbackSink(resolved),
        telemetry=KapyTelemetrySink(),
    )
