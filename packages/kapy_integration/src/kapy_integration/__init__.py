"""Independent Kapy Outbound SPI integration package loaded by VoltAgent at startup."""

from __future__ import annotations

from .adapter import KapyIntegrationAdapter, build_adapter
from .admission import KapyAdmissionProvider
from .artifact_store import KapyArtifactStore
from .callbacks import KapyActorCallbackSink
from .config import KapyIntegrationSettings
from .model_gateway import KapyModelGateway
from .telemetry import KapyTelemetrySink

__all__ = [
    "KapyActorCallbackSink",
    "KapyAdmissionProvider",
    "KapyArtifactStore",
    "KapyIntegrationAdapter",
    "KapyIntegrationSettings",
    "KapyModelGateway",
    "KapyTelemetrySink",
    "build_adapter",
]
