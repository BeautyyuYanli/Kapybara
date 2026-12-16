"""ArtifactStore SPI implementation backed by local FS or S3 storage."""

from __future__ import annotations

from collections.abc import Mapping

from voltagent.spi import ArtifactStore, TombstoneScopeType

from .config import KapyIntegrationSettings


class KapyArtifactStore(ArtifactStore):
    """Issues immutable artifact:// upload/download URLs and purges scopes on tombstone."""

    def __init__(self, settings: KapyIntegrationSettings) -> None:
        self._settings = settings

    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        raise NotImplementedError("KapyArtifactStore upload URL issuance is not yet implemented")

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        raise NotImplementedError("KapyArtifactStore download URL issuance is not yet implemented")

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        raise NotImplementedError("KapyArtifactStore tombstone purge is not yet implemented")
