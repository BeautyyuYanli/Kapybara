"""AdmissionProvider SPI implementation calling Kapy backend over HTTP."""

from __future__ import annotations

from voltagent.spi import AdmissionProvider, AdmissionRequest, AdmissionResult

from .config import KapyIntegrationSettings


class KapyAdmissionProvider(AdmissionProvider):
    """Resolves active agent config snapshots and ephemeral credentials from Kapy backend.

    Calls POST {backend_url}/internal/voltagent/wake-admission using X-Kapy-Internal-Token
    without importing apps/kapy/backend or touching Kapy's database directly.
    """

    def __init__(self, settings: KapyIntegrationSettings) -> None:
        self._settings = settings

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        raise NotImplementedError(
            f"HTTP wake-admission against {self._settings.backend_url} is not yet implemented"
        )
