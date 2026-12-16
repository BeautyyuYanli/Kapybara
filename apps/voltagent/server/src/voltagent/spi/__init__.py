"""Public SPI protocol and plugin loader exports for VoltAgent."""

from .loader import ENTRY_POINT_GROUP, load_integration
from .protocols import (
    ActorCallbackSink,
    AdmissionProvider,
    AdmissionPurpose,
    AdmissionRequest,
    AdmissionResult,
    ArtifactStore,
    IntegrationAdapter,
    ModelGateway,
    TelemetrySink,
    TombstoneScopeType,
)

__all__ = [
    "ENTRY_POINT_GROUP",
    "ActorCallbackSink",
    "AdmissionProvider",
    "AdmissionPurpose",
    "AdmissionRequest",
    "AdmissionResult",
    "ArtifactStore",
    "IntegrationAdapter",
    "ModelGateway",
    "TelemetrySink",
    "TombstoneScopeType",
    "load_integration",
]
