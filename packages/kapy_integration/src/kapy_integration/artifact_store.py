"""``ArtifactStore`` SPI implementation composing Kaly's local FS or S3 backends."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import httpx

from kaly.spi import (
    ArtifactStore,
    LocalFsArtifactStore,
    S3ArtifactStore,
    TombstoneScopeType,
)

from .config import KapyIntegrationSettings


class KapyArtifactStore(ArtifactStore):
    """Issues immutable ``artifact://`` URLs and purges scopes on Stage 3 tombstones.

    Selects either ``LocalFsArtifactStore`` (``artifact_backend="local_fs"``) or
    ``S3ArtifactStore`` (``artifact_backend="s3"``) from ``KapyIntegrationSettings``.

    Configuration & lifecycle invariants:
    - When ``artifact_backend == "s3"``, ``s3_bucket``, ``s3_access_key_id``, and
      ``s3_secret_access_key`` are validated eagerly; missing fields raise
      ``ValueError`` naming the missing ``KAPY_INTEGRATION_S3_*`` variables.
    - The optional ``client`` argument is forwarded only to ``S3ArtifactStore``
      (ignored under ``"local_fs"``); externally injected clients are not closed
      by ``aclose()``.
    - Local-filesystem helper methods (``local_fs_store``, ``root_dir``,
      ``sign_blob_token``, ``verify_blob_token``, ``write_blob``, ``read_blob``)
      operate only when ``artifact_backend == "local_fs"``; ``local_fs_store``
      returns ``None`` under ``"s3"`` while the remaining helpers raise
      ``RuntimeError``.
    """

    def __init__(
        self,
        settings: KapyIntegrationSettings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._backend: Literal["local_fs", "s3"] = settings.artifact_backend
        self._store: LocalFsArtifactStore | S3ArtifactStore

        if settings.artifact_backend == "s3":
            bucket = settings.s3_bucket
            access_key = (
                settings.s3_access_key_id.get_secret_value()
                if settings.s3_access_key_id is not None
                else None
            )
            secret_key = (
                settings.s3_secret_access_key.get_secret_value()
                if settings.s3_secret_access_key is not None
                else None
            )
            missing: list[str] = []
            if not bucket:
                missing.append("KAPY_INTEGRATION_S3_BUCKET")
            if not access_key:
                missing.append("KAPY_INTEGRATION_S3_ACCESS_KEY_ID")
            if not secret_key:
                missing.append("KAPY_INTEGRATION_S3_SECRET_ACCESS_KEY")
            if missing:
                raise ValueError(
                    "Missing required S3 settings for artifact_backend='s3': "
                    + ", ".join(missing)
                )
            assert bucket is not None and access_key is not None and secret_key is not None
            self._store = S3ArtifactStore(
                bucket=bucket,
                region=settings.s3_region,
                access_key_id=access_key,
                secret_access_key=secret_key,
                endpoint_url=settings.s3_endpoint_url,
                prefix=settings.s3_prefix,
                url_ttl_seconds=settings.artifact_url_ttl_seconds,
                client=client,
            )
        else:
            signing_secret = (
                settings.artifact_signing_secret.get_secret_value()
                if settings.artifact_signing_secret is not None
                else None
            )
            self._store = LocalFsArtifactStore(
                data_dir=settings.artifact_data_dir,
                base_url=settings.artifact_base_url,
                signing_secret=signing_secret,
                url_ttl_seconds=settings.artifact_url_ttl_seconds,
            )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(backend={self._backend!r})"

    @property
    def backend(self) -> Literal["local_fs", "s3"]:
        """Active storage backend identifier (``"local_fs"`` or ``"s3"``)."""
        return self._backend

    @property
    def local_fs_store(self) -> LocalFsArtifactStore | None:
        """Underlying ``LocalFsArtifactStore`` when ``backend == 'local_fs'``, else ``None``."""
        return self._store if isinstance(self._store, LocalFsArtifactStore) else None

    def _require_local_store(self, operation: str) -> LocalFsArtifactStore:
        if not isinstance(self._store, LocalFsArtifactStore):
            raise RuntimeError(
                f"'{operation}' is only supported when artifact_backend='local_fs' "
                f"(active backend: '{self._backend}')"
            )
        return self._store

    @property
    def root_dir(self) -> Path:
        """Resolved root directory for ``local_fs`` blobs; raises ``RuntimeError`` under ``s3``."""
        return self._require_local_store("root_dir").root_dir

    def sign_blob_token(
        self,
        *,
        action: Literal["upload", "download"],
        namespace: str,
        resource_group_id: str,
        artifact_id: str,
        filename: str | None = None,
        mime: str | None = None,
        ttl_seconds: int | None = None,
        now_epoch: float | None = None,
    ) -> str:
        """Sign an HMAC blob token (``local_fs`` backend only)."""
        return self._require_local_store("sign_blob_token").sign_blob_token(
            action=action,
            namespace=namespace,
            resource_group_id=resource_group_id,
            artifact_id=artifact_id,
            filename=filename,
            mime=mime,
            ttl_seconds=ttl_seconds,
            now_epoch=now_epoch,
        )

    def verify_blob_token(
        self,
        token: str,
        *,
        expected_action: Literal["upload", "download"] | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Verify an HMAC blob token and return validated claims (``local_fs`` backend only)."""
        return self._require_local_store("verify_blob_token").verify_blob_token(
            token,
            expected_action=expected_action,
            now_epoch=now_epoch,
        )

    def write_blob(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        artifact_id: str,
        data: bytes,
        filename: str = "blob",
        mime: str = "application/octet-stream",
    ) -> dict[str, Any]:
        """Atomically persist a blob and sidecar metadata (``local_fs`` backend only)."""
        return self._require_local_store("write_blob").write_blob(
            namespace=namespace,
            resource_group_id=resource_group_id,
            artifact_id=artifact_id,
            data=data,
            filename=filename,
            mime=mime,
        )

    def read_blob(self, *, namespace: str, artifact_uri: str) -> tuple[bytes, dict[str, Any]]:
        """Read blob bytes and metadata strictly inside ``namespace`` (``local_fs`` only)."""
        return self._require_local_store("read_blob").read_blob(
            namespace=namespace,
            artifact_uri=artifact_uri,
        )

    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        """Allocate an immutable ``artifact://`` URI and return a short-lived upload descriptor."""
        return await self._store.issue_upload_url(
            namespace=namespace,
            resource_group_id=resource_group_id,
            filename=filename,
            mime=mime,
        )

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        """Issue a short-lived download URL scoped strictly to ``namespace``."""
        return await self._store.issue_download_url(
            namespace=namespace,
            artifact_uri=artifact_uri,
        )

    async def delete_blob(
        self,
        *,
        namespace: str,
        artifact_uri: str,
        resource_group_id: str | None = None,
    ) -> bool:
        """Delete a single artifact blob scoped to ``namespace`` (delegates to local_fs or s3)."""
        return await self._store.delete_blob(
            namespace=namespace,
            artifact_uri=artifact_uri,
            resource_group_id=resource_group_id,
        )

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        """Physically purge all blobs matching a Stage 3 tombstone scope."""
        await self._store.purge_scope(scope_type=scope_type, scope_id=scope_id)

    async def aclose(self) -> None:
        """Close the owned HTTP pool when backed by ``S3ArtifactStore``; no-op for ``local_fs``."""
        if isinstance(self._store, S3ArtifactStore):
            await self._store.close()


__all__ = ["KapyArtifactStore"]
