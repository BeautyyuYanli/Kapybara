"""Tests for KapyArtifactStore (local_fs and s3) and KapyTelemetrySink."""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

import kapy_integration.telemetry as telemetry_mod
from kaly.spi import KalyMetrics, LocalFsArtifactStore, render_prometheus_metrics
from kapy_integration import (
    KapyArtifactStore,
    KapyIntegrationSettings,
    KapyTelemetrySink,
)

from .conftest import spy_owned_async_clients


class _CountingSpanExporter(InMemorySpanExporter):
    """InMemorySpanExporter subclass counting shutdown() invocations."""

    def __init__(self) -> None:
        super().__init__()
        self.shutdown_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        super().shutdown()


async def test_artifact_store_local_fs_full_lifecycle_and_settings_forwarding(
    tmp_path: Path,
) -> None:
    """local_fs forwards signing secret/TTL, isolates namespaces, and purges scopes."""
    settings = KapyIntegrationSettings(
        artifact_backend="local_fs",
        artifact_data_dir=str(tmp_path),
        artifact_base_url="http://gw.kapy.local:8000",
        artifact_signing_secret=SecretStr("local-signing-secret-xyz"),
        artifact_url_ttl_seconds=300,
    )
    store = KapyArtifactStore(settings)
    assert store.backend == "local_fs"
    assert isinstance(store.local_fs_store, LocalFsArtifactStore)
    assert store.local_fs_store.root_dir == (tmp_path / "artifacts").resolve()
    assert store.root_dir == (tmp_path / "artifacts").resolve()
    assert "local-signing-secret-xyz" not in repr(store)

    upload_desc = await store.issue_upload_url(
        namespace="ns_a",
        resource_group_id="rg_1",
        filename="report.txt",
        mime="text/plain",
    )
    artifact_uri = upload_desc["artifact_uri"]
    assert artifact_uri.startswith("artifact://")
    assert upload_desc["method"] == "PUT"
    assert upload_desc["upload_url"].startswith("http://gw.kapy.local:8000/v3/artifacts/blob/")

    # Independent verifier confirms artifact_signing_secret was forwarded to LocalFsArtifactStore
    independent_verifier = LocalFsArtifactStore(
        data_dir=tmp_path,
        signing_secret="local-signing-secret-xyz",
    )
    claims = independent_verifier.verify_blob_token(
        upload_desc["token"], expected_action="upload"
    )
    assert claims["ns"] == "ns_a"
    assert claims["rg"] == "rg_1"
    artifact_id = claims["id"]

    wrong_secret_verifier = LocalFsArtifactStore(
        data_dir=tmp_path,
        signing_secret="wrong-signing-secret",
    )
    with pytest.raises(ValueError, match="signature"):
        wrong_secret_verifier.verify_blob_token(upload_desc["token"], expected_action="upload")

    # Default TTL (artifact_url_ttl_seconds=300) applies when ttl_seconds is omitted
    default_ttl_token = store.sign_blob_token(
        action="download",
        namespace="ns_a",
        resource_group_id="rg_1",
        artifact_id=artifact_id,
        filename="report.txt",
        mime="text/plain",
        now_epoch=1700000000.0,
    )
    verified = store.verify_blob_token(
        default_ttl_token,
        expected_action="download",
        now_epoch=1700000030.0,
    )
    assert verified["act"] == "download"
    assert verified["id"] == artifact_id
    assert verified["exp"] == 1700000300

    # write_blob + read_blob + issue_download_url
    payload = b"immutable artifact content"
    meta = store.write_blob(
        namespace="ns_a",
        resource_group_id="rg_1",
        artifact_id=artifact_id,
        data=payload,
        filename="report.txt",
        mime="text/plain",
    )
    assert meta["size"] == len(payload)

    raw, read_meta = store.read_blob(namespace="ns_a", artifact_uri=artifact_uri)
    assert raw == payload
    assert read_meta["filename"] == "report.txt"

    download_url = await store.issue_download_url(namespace="ns_a", artifact_uri=artifact_uri)
    assert download_url.startswith("http://gw.kapy.local:8000/v3/artifacts/blob/")

    # Cross-namespace download must fail with FileNotFoundError
    with pytest.raises(FileNotFoundError):
        await store.issue_download_url(namespace="ns_b", artifact_uri=artifact_uri)

    # purge_scope removes matching resource_group blobs
    await store.purge_scope(scope_type="resource_group", scope_id="rg_1")
    with pytest.raises(FileNotFoundError):
        await store.issue_download_url(namespace="ns_a", artifact_uri=artifact_uri)

    # Namespace-level purge_scope removes all resource groups inside the namespace
    up_ns = await store.issue_upload_url(
        namespace="ns_purge",
        resource_group_id="rg_2",
        filename="data.bin",
        mime="application/octet-stream",
    )
    ns_claims = store.verify_blob_token(up_ns["token"], expected_action="upload")
    store.write_blob(
        namespace="ns_purge",
        resource_group_id="rg_2",
        artifact_id=ns_claims["id"],
        data=b"abc",
    )
    await store.purge_scope(scope_type="namespace", scope_id="ns_purge")
    with pytest.raises(FileNotFoundError):
        await store.issue_download_url(namespace="ns_purge", artifact_uri=up_ns["artifact_uri"])

    # aclose() is a safe no-op for local_fs
    await store.aclose()


def test_artifact_store_s3_config_validation_names_missing_env_vars() -> None:
    """Missing S3 credentials or bucket raise ValueError naming missing KAPY_INTEGRATION_S3_*."""
    with pytest.raises(ValueError) as exc_all:
        KapyArtifactStore(KapyIntegrationSettings(artifact_backend="s3"))
    msg_all = str(exc_all.value)
    assert "KAPY_INTEGRATION_S3_BUCKET" in msg_all
    assert "KAPY_INTEGRATION_S3_ACCESS_KEY_ID" in msg_all
    assert "KAPY_INTEGRATION_S3_SECRET_ACCESS_KEY" in msg_all

    with pytest.raises(ValueError) as exc_partial:
        KapyArtifactStore(
            KapyIntegrationSettings(
                artifact_backend="s3",
                s3_bucket="my-bucket",
                s3_access_key_id=SecretStr("ak_only"),
            )
        )
    assert "KAPY_INTEGRATION_S3_SECRET_ACCESS_KEY" in str(exc_partial.value)
    assert "KAPY_INTEGRATION_S3_BUCKET" not in str(exc_partial.value)


async def test_artifact_store_s3_sigv4_delegation_guards_and_aclose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """s3 mode forwards region/bucket/prefix, guards local_fs helpers, and closes owned pool."""
    deleted_keys: list[str] = []
    list_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert "AWS4-HMAC-SHA256" in request.headers.get("Authorization", "")
        assert "/ap-northeast-1/s3/aws4_request" in request.headers.get("Authorization", "")
        if request.method == "GET":
            params = dict(request.url.params)
            list_requests.append(params)
            prefix = params.get("prefix", "")
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<ListBucketResult>"
                "<IsTruncated>false</IsTruncated>"
                f"<Contents><Key>{prefix}rg_1/art_from_list</Key></Contents>"
                "</ListBucketResult>"
            )
            return httpx.Response(200, text=xml)
        if request.method == "DELETE":
            deleted_keys.append(request.url.path)
            return httpx.Response(204)
        return httpx.Response(405)

    settings = KapyIntegrationSettings(
        artifact_backend="s3",
        s3_bucket="kapy-blobs",
        s3_region="ap-northeast-1",
        s3_endpoint_url="http://minio.local:9000",
        s3_access_key_id=SecretStr("AKIAIOSFODNN7EXAMPLE"),
        s3_secret_access_key=SecretStr("wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        s3_prefix="kapy-artifacts",
        artifact_url_ttl_seconds=450,
    )

    external = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = KapyArtifactStore(settings, client=external)
    assert store.backend == "s3"
    assert store.local_fs_store is None
    assert "wJalrXUtnFEMI" not in repr(store)

    # Local-FS-only helpers must raise RuntimeError mentioning local_fs under s3
    with pytest.raises(RuntimeError, match="local_fs"):
        _ = store.root_dir
    with pytest.raises(RuntimeError, match="local_fs"):
        store.sign_blob_token(
            action="upload",
            namespace="default",
            resource_group_id="rg_1",
            artifact_id="art_1",
        )
    with pytest.raises(RuntimeError, match="local_fs"):
        store.verify_blob_token("abc.def")
    with pytest.raises(RuntimeError, match="local_fs"):
        store.write_blob(
            namespace="default",
            resource_group_id="rg_1",
            artifact_id="art_1",
            data=b"hi",
        )
    with pytest.raises(RuntimeError, match="local_fs"):
        store.read_blob(namespace="default", artifact_uri="artifact://art_1")

    # SigV4 upload URL verifies bucket, prefix, non-default region, credential, and TTL
    upload_desc = await store.issue_upload_url(
        namespace="ns_s3",
        resource_group_id="rg_1",
        filename="doc.pdf",
        mime="application/pdf",
    )
    assert upload_desc["key"].startswith("kapy-artifacts/ns_s3/rg_1/")
    parsed_upload = urllib.parse.urlparse(upload_desc["upload_url"])
    qs = urllib.parse.parse_qs(parsed_upload.query)
    assert parsed_upload.scheme == "http"
    assert parsed_upload.netloc == "minio.local:9000"
    assert parsed_upload.path == f"/kapy-blobs/{upload_desc['key']}"
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-Expires"] == ["450"]
    assert "AKIAIOSFODNN7EXAMPLE/" in qs["X-Amz-Credential"][0]
    assert qs["X-Amz-Credential"][0].endswith("/ap-northeast-1/s3/aws4_request")
    assert "X-Amz-Signature" in qs

    # Uncached download URL triggers SigV4 ListObjectsV2 and returns SigV4 GET URL
    download_url = await store.issue_download_url(
        namespace="ns_s3",
        artifact_uri="artifact://art_from_list",
    )
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in download_url
    assert "art_from_list" in download_url
    assert {"list-type": "2", "prefix": "kapy-artifacts/ns_s3/"} in list_requests

    # purge_scope issues SigV4 ListObjectsV2 + DeleteObject
    await store.purge_scope(scope_type="namespace", scope_id="ns_s3")
    expected_delete_suffix = "/kapy-blobs/kapy-artifacts/ns_s3/rg_1/art_from_list"
    assert any(path.endswith(expected_delete_suffix) for path in deleted_keys)

    # External client is not closed by store.aclose()
    await store.aclose()
    assert external.is_closed is False
    await external.aclose()

    # Owned client path materializes an httpx.AsyncClient and closes it via aclose() -> S3.close()
    owned_clients = spy_owned_async_clients(monkeypatch, transport=httpx.MockTransport(handler))
    owned_store = KapyArtifactStore(settings)
    await owned_store.purge_scope(scope_type="namespace", scope_id="ns_s3")
    assert len(owned_clients) == 1
    assert not owned_clients[0].is_closed

    await owned_store.aclose()
    assert owned_clients[0].is_closed


async def test_telemetry_sink_scrubs_secrets_preserves_tokens_and_attributes_owner_rg() -> None:
    """KapyTelemetrySink delegates to OtelTelemetrySink with scrubbing and single shutdown."""
    span_exporter = _CountingSpanExporter()
    metric_reader = InMemoryMetricReader()
    prom_metrics = KalyMetrics()

    settings = KapyIntegrationSettings(otel_service_name="kapy-integration-test")
    sink = KapyTelemetrySink(
        settings,
        metrics=prom_metrics,
        span_exporter=span_exporter,
        metric_reader=metric_reader,
    )
    assert sink.metrics is prom_metrics

    await sink.record_usage(
        metrics={
            "event": "machine_idle_stop",
            "backend_type": "docker",
            "namespace": "default",
            "resource_group_id": "rg_borrower",
            "owner_resource_group_id": "rg_owner",
            "thread_id": "th_high_cardinality",
            "input_tokens": 310,
            "output_tokens": 90,
            "total_tokens": 400,
            "api_key": "sk-secret-do-not-leak-123456789",
            "x-api-key": "sk-another-secret-123456789",
            "auth_token": "internal-auth-token-secret",
            "note": "Authorization: Bearer supersecretbearertoken123",
            "pending_work_queue_depth": 4,
        }
    )

    # Prometheus metrics reflect owner RG attribution and never contain secrets
    prom_bytes, _ = render_prometheus_metrics(sink.metrics)
    prom_text = prom_bytes.decode("utf-8")
    assert (
        'kaly_machine_idle_stops_total{backend_type="docker",machine_owner_rg_id="rg_owner"}'
        " 1.0"
    ) in prom_text
    assert "kaly_pending_work_queue_depth 4.0" in prom_text
    assert "sk-secret-do-not-leak" not in prom_text
    assert "internal-auth-token-secret" not in prom_text

    # OTel span contains service.name resource, scrubbed secrets, tokens, and normalized owner RG
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].resource.attributes["service.name"] == "kapy-integration-test"
    attrs = dict(spans[0].attributes or {})
    assert attrs["input_tokens"] == 310
    assert attrs["output_tokens"] == 90
    assert attrs["total_tokens"] == 400
    assert attrs["api_key"] == "[REDACTED]"
    assert attrs["x-api-key"] == "[REDACTED]"
    assert attrs["auth_token"] == "[REDACTED]"
    assert attrs["note"] == "[REDACTED]"
    assert attrs["machine_owner_rg_id"] == "rg_owner"
    assert attrs["billing_resource_group_id"] == "rg_owner"

    # OTel counter records low-cardinality labels only
    metrics_data = metric_reader.get_metrics_data()
    assert metrics_data is not None
    points = [
        pt
        for rm in metrics_data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
        if m.name == "kaly.usage.events"
        for pt in m.data.data_points  # type: ignore[union-attr]
    ]
    assert len(points) == 1
    counter_attrs = dict(points[0].attributes or {})
    assert counter_attrs["event"] == "machine_idle_stop"
    assert counter_attrs["machine_owner_rg_id"] == "rg_owner"
    assert "thread_id" not in counter_attrs
    assert "api_key" not in counter_attrs

    # shutdown() followed by aclose() shuts down the exporter exactly once
    assert span_exporter.shutdown_calls == 0
    sink.shutdown()
    await sink.aclose()
    assert span_exporter.shutdown_calls == 1

    # Default zero-arg construction succeeds without OTEL endpoint configured
    default_sink = KapyTelemetrySink()
    await default_sink.record_usage(metrics={"input_tokens": 5, "api_key": "sk-default-123456789"})
    await default_sink.aclose()


def test_telemetry_sink_forwards_otel_endpoint_and_service_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KapyTelemetrySink forwards otel_endpoint and otel_service_name to OtelTelemetrySink."""
    captured_kwargs: dict[str, Any] = {}
    real_cls = telemetry_mod.OtelTelemetrySink

    def _spy_otel_sink(**kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        # Inject in-memory exporter/reader so no real OTLP network exporter is started
        kwargs["span_exporter"] = InMemorySpanExporter()
        kwargs["metric_reader"] = InMemoryMetricReader()
        return real_cls(**kwargs)

    monkeypatch.setattr(telemetry_mod, "OtelTelemetrySink", _spy_otel_sink)
    settings = KapyIntegrationSettings(
        otel_endpoint="http://otel-collector.local:4318/",
        otel_service_name="kaly-kapy-worker",
    )
    sink = KapyTelemetrySink(settings)
    try:
        assert captured_kwargs["otlp_endpoint"] == "http://otel-collector.local:4318"
        assert captured_kwargs["service_name"] == "kaly-kapy-worker"
    finally:
        sink.shutdown()


@pytest.mark.asyncio
async def test_kapy_artifact_store_delegates_delete_blob(tmp_path: Path) -> None:
    """P1-2: KapyArtifactStore local_fs & S3 end-to-end write/read/delete through SPI plumbing."""
    from pydantic import SecretStr

    from kaly.spi.plumbing import delete_artifact_blob, read_artifact_blob, write_artifact_blob
    from kapy_integration.artifact_store import KapyArtifactStore

    # 1. Local FS backend: artifact_data_dir targets tmp_path (zero .kaly-data pollution).
    art_dir = tmp_path / "kapy_art"
    local_settings = KapyIntegrationSettings(
        artifact_backend="local_fs",
        artifact_data_dir=str(art_dir),
    )
    store = KapyArtifactStore(local_settings)
    assert store.root_dir == (art_dir / "artifacts").resolve()
    uri = await write_artifact_blob(
        store,
        namespace="ns_del",
        resource_group_id="rg_del",
        filename="snap.tar.zst",
        mime="application/zstd",
        data=b"snapshot-bytes",
        http_client=None,  # type: ignore[arg-type]
    )
    got_bytes, got_meta = await read_artifact_blob(
        store,
        namespace="ns_del",
        artifact_uri=uri,
        http_client=None,  # type: ignore[arg-type]
    )
    assert got_bytes == b"snapshot-bytes"
    assert got_meta.get("mime") == "application/zstd"
    assert (
        await delete_artifact_blob(
            store,
            namespace="ns_del",
            artifact_uri=uri,
            resource_group_id="rg_del",
        )
        is True
    )
    assert (
        await delete_artifact_blob(
            store,
            namespace="ns_del",
            artifact_uri=uri,
            resource_group_id="rg_del",
        )
        is False
    )

    # 2. Real KapyArtifactStore(artifact_backend="s3") through MockTransport (no private attrs!):
    #    write_artifact_blob & read_artifact_blob skip local fast path cleanly, and delete works.
    objects: dict[str, tuple[bytes, str]] = {}

    def _s3_handler(request: httpx.Request) -> httpx.Response:
        bucket_prefix = "/kapy-s3-bucket/"
        raw_path = request.url.path
        if request.method == "PUT" and raw_path.startswith(bucket_prefix):
            key = raw_path[len(bucket_prefix) :]
            objects[key] = (
                request.content,
                request.headers.get("content-type", "application/octet-stream"),
            )
            return httpx.Response(200)
        if request.method == "GET" and request.url.params.get("list-type") == "2":
            pref = request.url.params.get("prefix", "")
            matched = [k for k in sorted(objects) if k.startswith(pref)]
            items = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in matched)
            xml = (
                "<ListBucketResult>"
                f"<IsTruncated>false</IsTruncated>{items}"
                "</ListBucketResult>"
            )
            return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})
        if request.method == "GET" and raw_path.startswith(bucket_prefix):
            key = raw_path[len(bucket_prefix) :]
            if key not in objects:
                return httpx.Response(404)
            body, ctype = objects[key]
            return httpx.Response(200, content=body, headers={"Content-Type": ctype})
        if request.method == "DELETE" and raw_path.startswith(bucket_prefix):
            key = raw_path[len(bucket_prefix) :]
            objects.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_s3_handler)) as s3_client:
        s3_settings = KapyIntegrationSettings(
            artifact_backend="s3",
            s3_bucket="kapy-s3-bucket",
            s3_region="us-east-1",
            s3_access_key_id=SecretStr("AKIAS3TEST"),
            s3_secret_access_key=SecretStr("secret-s3-key"),
            s3_endpoint_url="http://minio.test:9000",
            s3_prefix="kapy/art",
        )
        s3_store = KapyArtifactStore(s3_settings, client=s3_client)
        assert s3_store.local_fs_store is None

        s3_uri = await write_artifact_blob(
            s3_store,
            namespace="ns_s3",
            resource_group_id="rg_s3",
            filename="snap.tar.zst",
            mime="application/zstd",
            data=b"s3-snapshot-payload",
            http_client=s3_client,
        )
        s3_data, s3_meta = await read_artifact_blob(
            s3_store,
            namespace="ns_s3",
            artifact_uri=s3_uri,
            http_client=s3_client,
        )
        assert s3_data == b"s3-snapshot-payload"
        assert s3_meta["mime"] == "application/zstd"

        # Wrong RG cannot delete the object
        assert (
            await delete_artifact_blob(
                s3_store,
                namespace="ns_s3",
                artifact_uri=s3_uri,
                resource_group_id="rg_other",
            )
            is False
        )
        # Correct RG deletes object and evicts cache so repeat returns False
        assert (
            await delete_artifact_blob(
                s3_store,
                namespace="ns_s3",
                artifact_uri=s3_uri,
                resource_group_id="rg_s3",
            )
            is True
        )
        assert (
            await delete_artifact_blob(
                s3_store,
                namespace="ns_s3",
                artifact_uri=s3_uri,
                resource_group_id="rg_s3",
            )
            is False
        )
        assert objects == {}
