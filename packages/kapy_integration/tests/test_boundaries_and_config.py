"""Import boundary, packaging, configuration, adapter lifecycle, and loader tests."""

from __future__ import annotations

import ast
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

import kapy_integration
from kaly.spi import (
    ActorCallbackSink,
    AdmissionProvider,
    AdmissionRequest,
    ArtifactStore,
    IntegrationAdapter,
    ModelGateway,
    StreamingModelGateway,
    TelemetrySink,
    load_integration,
    register_host_asgi,
)
from kapy_integration import (
    KapyActorCallbackSink,
    KapyAdmissionProvider,
    KapyArtifactStore,
    KapyIntegrationAdapter,
    KapyIntegrationSettings,
    KapyModelGateway,
    KapyTelemetrySink,
    build_adapter,
)
from kapy_integration.adapter import build_adapter as adapter_build_adapter

from .conftest import spy_owned_async_clients

PACKAGE_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = PACKAGE_DIR / "src" / "kapy_integration"

EXPECTED_SOURCE_MODULES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "_http.py",
        "adapter.py",
        "admission.py",
        "artifact_store.py",
        "callbacks.py",
        "config.py",
        "model_gateway.py",
        "telemetry.py",
    }
)
ALLOWED_THIRD_PARTY_ROOTS: frozenset[str] = frozenset(
    {"httpx", "pydantic", "pydantic_settings"}
)
FORBIDDEN_ROOTS: frozenset[str] = frozenset(
    {
        "kapy",
        "opentelemetry",
        "fastapi",
        "starlette",
        "sqlalchemy",
        "sqlmodel",
        "redis",
        "valkey",
        "prometheus_client",
        "pydantic_ai",
    }
)


def _extract_absolute_imports(source_path: Path) -> list[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return modules


def test_ast_import_boundary_strictly_enforced() -> None:
    """Every module in src/ must import only stdlib, declared deps, and kaly.spi.*."""
    py_files = sorted(SRC_DIR.rglob("*.py"))
    discovered_names = {path.name for path in py_files}
    assert EXPECTED_SOURCE_MODULES <= discovered_names

    stdlib_modules = sys.stdlib_module_names
    violations: list[str] = []

    for path in py_files:
        for mod in _extract_absolute_imports(path):
            root = mod.split(".", 1)[0]
            if root in FORBIDDEN_ROOTS:
                violations.append(f"{path.name}: forbidden module '{mod}'")
                continue
            if root == "kaly":
                if mod != "kaly.spi" and not mod.startswith("kaly.spi."):
                    violations.append(
                        f"{path.name}: non-SPI kaly import '{mod}' is forbidden"
                    )
                continue
            if root == "kapy_integration":
                continue
            if root in stdlib_modules or root in ALLOWED_THIRD_PARTY_ROOTS:
                continue
            violations.append(f"{path.name}: undeclared import '{mod}'")

    assert not violations, f"Import boundary violations: {violations}"


def test_runtime_import_never_loads_kapy_modules() -> None:
    """Importing kapy_integration in a clean subprocess must never load kapy.*."""
    code = (
        "import sys, kapy_integration; "
        "adapter = kapy_integration.build_adapter(); "
        "bad = [m for m in sys.modules if m == 'kapy' or m.startswith('kapy.')]; "
        "assert not bad, f'Loaded forbidden kapy modules: {bad}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_pyproject_entry_point_and_dependencies() -> None:
    """Verify kaly.integrations entry point and absence of forbidden dependencies."""
    data = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    ep = data["project"]["entry-points"]["kaly.integrations"]
    assert ep["kapy"] == "kapy_integration.adapter:build_adapter"

    deps = [dep.lower() for dep in data["project"]["dependencies"]]
    for forbidden in (
        "kapy-backend",
        "kapy",
        "kaly-member",
        "kaly_member",
        "opentelemetry",
        "fastapi",
        "redis",
    ):
        assert not any(
            dep == forbidden or dep.startswith((f"{forbidden}>", f"{forbidden}=", f"{forbidden}["))
            for dep in deps
        ), f"Unexpected dependency matching {forbidden!r} in {deps}"


def test_settings_defaults_env_vars_aliases_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify KapyIntegrationSettings defaults, primary/alias env vars, and validators."""
    defaults = KapyIntegrationSettings()
    assert defaults.kapy_base_url == "http://127.0.0.1:8001"
    assert defaults.internal_token is None
    assert defaults.resolve_internal_token() is None
    assert defaults.http_timeout_seconds == 15.0
    timeout = defaults.build_http_timeout()
    assert timeout.read == 15.0
    assert timeout.write == 15.0
    assert timeout.connect == 5.0
    assert timeout.pool == 5.0
    assert defaults.admission_retry_attempts == 3
    assert defaults.callback_retry_attempts == 3
    assert defaults.artifact_backend == "local_fs"
    assert defaults.artifact_data_dir == ".kaly-data"
    assert defaults.artifact_base_url == "http://127.0.0.1:8000"
    assert defaults.artifact_signing_secret is None
    assert defaults.artifact_url_ttl_seconds == 600
    assert defaults.s3_bucket is None
    assert defaults.s3_region == "us-east-1"
    assert defaults.s3_endpoint_url is None
    assert defaults.s3_access_key_id is None
    assert defaults.s3_secret_access_key is None
    assert defaults.s3_prefix == "artifacts"
    assert defaults.otel_endpoint is None
    assert defaults.otel_service_name is None

    # Primary env vars (including whitespace stripping on secrets)
    monkeypatch.setenv("KAPY_INTEGRATION_BASE_URL", "https://kapy.internal:9001///")
    monkeypatch.setenv("KAPY_INTEGRATION_INTERNAL_TOKEN", "  secret-tok-123  ")
    monkeypatch.setenv("KAPY_INTEGRATION_HTTP_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("KAPY_INTEGRATION_ADMISSION_RETRY_ATTEMPTS", "5")
    monkeypatch.setenv("KAPY_INTEGRATION_CALLBACK_RETRY_ATTEMPTS", "4")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_BACKEND", "s3")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_DATA_DIR", "/var/lib/kapy-artifacts")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_BASE_URL", "https://gw.internal:8000/")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_SIGNING_SECRET", "  sign-key-xyz  ")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_URL_TTL_SECONDS", "900")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_BUCKET", "  kapy-blobs  ")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_REGION", "ap-northeast-1")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_ENDPOINT_URL", "http://minio.local:9000/")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_ACCESS_KEY_ID", "  minio-ak  ")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_SECRET_ACCESS_KEY", "  minio-sk  ")
    monkeypatch.setenv("KAPY_INTEGRATION_S3_PREFIX", "custom/prefix")
    monkeypatch.setenv("KAPY_INTEGRATION_OTEL_ENDPOINT", "http://otel:4318/")
    monkeypatch.setenv("KAPY_INTEGRATION_OTEL_SERVICE_NAME", "kaly-kapy")

    loaded = KapyIntegrationSettings()
    assert loaded.kapy_base_url == "https://kapy.internal:9001"
    assert loaded.resolve_internal_token() == "secret-tok-123"
    assert loaded.internal_token is not None
    assert loaded.internal_token.get_secret_value() == "secret-tok-123"
    assert loaded.artifact_signing_secret is not None
    assert loaded.artifact_signing_secret.get_secret_value() == "sign-key-xyz"
    assert loaded.s3_access_key_id is not None
    assert loaded.s3_access_key_id.get_secret_value() == "minio-ak"
    assert loaded.s3_secret_access_key is not None
    assert loaded.s3_secret_access_key.get_secret_value() == "minio-sk"
    assert loaded.http_timeout_seconds == 2.5
    small_timeout = loaded.build_http_timeout()
    assert small_timeout.connect == 2.5
    assert small_timeout.pool == 2.5
    assert small_timeout.read == 2.5
    assert loaded.admission_retry_attempts == 5
    assert loaded.callback_retry_attempts == 4
    assert loaded.artifact_backend == "s3"
    assert loaded.artifact_data_dir == "/var/lib/kapy-artifacts"
    assert loaded.artifact_base_url == "https://gw.internal:8000"
    assert loaded.artifact_url_ttl_seconds == 900
    assert loaded.s3_bucket == "kapy-blobs"
    assert loaded.s3_region == "ap-northeast-1"
    assert loaded.s3_endpoint_url == "http://minio.local:9000"
    assert loaded.s3_prefix == "custom/prefix"
    assert loaded.otel_endpoint == "http://otel:4318"
    assert loaded.otel_service_name == "kaly-kapy"

    # Secrets must never appear in repr(settings)
    rendered = repr(loaded)
    assert "secret-tok-123" not in rendered
    assert "sign-key-xyz" not in rendered
    assert "minio-ak" not in rendered
    assert "minio-sk" not in rendered

    # Explicit Python kwargs override env vars via populate_by_name=True
    overridden = KapyIntegrationSettings(
        kapy_base_url="http://explicit-kwarg:8001/",
        http_timeout_seconds=12.0,
        artifact_backend="local_fs",
    )
    assert overridden.kapy_base_url == "http://explicit-kwarg:8001"
    assert overridden.http_timeout_seconds == 12.0
    assert overridden.artifact_backend == "local_fs"

    # Alias env vars when primary vars are unset
    for key in (
        "KAPY_INTEGRATION_BASE_URL",
        "KAPY_INTEGRATION_HTTP_TIMEOUT_SECONDS",
        "KAPY_INTEGRATION_ARTIFACT_BACKEND",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KAPY_INTEGRATION_KAPY_BASE_URL", "http://kapy-base-alias:8001/")
    monkeypatch.setenv("KAPY_INTEGRATION_TIMEOUT_SECONDS", "8.0")
    monkeypatch.setenv("KAPY_INTEGRATION_ARTIFACT_MODE", "local")
    monkeypatch.setenv("KAPY_INTEGRATION_INTERNAL_TOKEN", "   ")
    monkeypatch.setenv("KAPY_INTEGRATION_OTEL_ENDPOINT", "  ")

    aliased = KapyIntegrationSettings()
    assert aliased.kapy_base_url == "http://kapy-base-alias:8001"
    assert aliased.http_timeout_seconds == 8.0
    assert aliased.artifact_backend == "local_fs"
    assert aliased.internal_token is None
    assert aliased.resolve_internal_token() is None
    assert aliased.otel_endpoint is None

    # Precedence: BASE_URL > BACKEND_URL > KAPY_BASE_URL
    monkeypatch.setenv("KAPY_INTEGRATION_BACKEND_URL", "http://backend-alias:8001/")
    assert KapyIntegrationSettings().kapy_base_url == "http://backend-alias:8001"
    monkeypatch.setenv("KAPY_INTEGRATION_BASE_URL", "http://primary-wins:8001")
    assert KapyIntegrationSettings().kapy_base_url == "http://primary-wins:8001"

    # Validation constraints with failing field checks
    for field_name, bad_value in (
        ("http_timeout_seconds", 0),
        ("admission_retry_attempts", 0),
        ("callback_retry_attempts", 11),
        ("kapy_base_url", "   "),
        ("artifact_url_ttl_seconds", 0),
    ):
        with pytest.raises(ValidationError) as err:
            KapyIntegrationSettings.model_validate({field_name: bad_value})
        assert any(field_name in e["loc"] for e in err.value.errors()), err.value.errors()


def test_build_adapter_loader_discovery_and_register_host_asgi() -> None:
    """Verify entry-point loading, exports, default-env build, and register_host_asgi."""
    assert kapy_integration.build_adapter is adapter_build_adapter
    for expected_name in (
        "build_adapter",
        "KapyIntegrationAdapter",
        "KapyIntegrationSettings",
        "KapyAdmissionProvider",
        "KapyModelGateway",
        "KapyArtifactStore",
        "KapyActorCallbackSink",
        "KapyTelemetrySink",
    ):
        assert hasattr(kapy_integration, expected_name)

    # Discover via real entry point name AND explicit module:factory paths
    for spec in (
        "kapy",
        "kapy_integration.adapter:build_adapter",
        "kapy_integration:build_adapter",
    ):
        adapter = load_integration(spec)
        assert isinstance(adapter, IntegrationAdapter)
        assert isinstance(adapter, KapyIntegrationAdapter)
        assert adapter.name == "kapy"
        assert adapter.host_asgi_app is None
        assert isinstance(adapter.admission, AdmissionProvider)
        assert isinstance(adapter.admission, KapyAdmissionProvider)
        assert isinstance(adapter.model_gateway, ModelGateway)
        assert isinstance(adapter.model_gateway, StreamingModelGateway)
        assert isinstance(adapter.model_gateway, KapyModelGateway)
        assert isinstance(adapter.artifact_store, ArtifactStore)
        assert isinstance(adapter.artifact_store, KapyArtifactStore)
        assert isinstance(adapter.actor_callbacks, ActorCallbackSink)
        assert isinstance(adapter.actor_callbacks, KapyActorCallbackSink)
        assert isinstance(adapter.telemetry, TelemetrySink)
        assert isinstance(adapter.telemetry, KapyTelemetrySink)

    base_adapter = build_adapter()

    async def dummy_host_app(scope: Any, receive: Any, send: Any) -> None:
        return None

    mounted = register_host_asgi(base_adapter, dummy_host_app)
    assert isinstance(mounted, KapyIntegrationAdapter)
    assert mounted.host_asgi_app is dummy_host_app
    assert base_adapter.host_asgi_app is None


async def test_adapter_aclose_materializes_and_closes_all_owned_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KapyIntegrationAdapter.aclose() closes all owned HTTP pools and handles fallback/errors."""

    def router_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/kaly/wake-admission":
            return httpx.Response(
                200,
                json={
                    "config_hash": "sha256:h1",
                    "runtime_config": {"model": "gpt-5"},
                    "ephemeral_credentials": {"api_key": "sk-test-123"},
                },
            )
        if request.url.path == "/internal/kaly/actor-callbacks":
            return httpx.Response(200, json={"status": "accepted", "event_type": "t"})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )
        # S3 ListObjectsV2 response
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>"
        )
        return httpx.Response(200, text=xml)

    owned_clients = spy_owned_async_clients(
        monkeypatch, transport=httpx.MockTransport(router_handler)
    )
    adapter = build_adapter(
        KapyIntegrationSettings(
            kapy_base_url="http://kapy.test:8001",
            internal_token=SecretStr("tok-1"),
            artifact_backend="s3",
            s3_bucket="test-bucket",
            s3_endpoint_url="http://minio.test:9000",
            s3_access_key_id=SecretStr("ak"),
            s3_secret_access_key=SecretStr("sk"),
        )
    )

    # Materialize owned HTTP clients in all 4 HTTP-backed SPIs
    await adapter.admission.admit(
        AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id="agt_1")
    )
    await adapter.model_gateway.invoke(
        provider_config={"kind": "openai", "model": "gpt-5"},
        credentials={"api_key": "sk-test-123", "base_url": "http://llm.test/v1"},
        payload={"messages": [{"role": "user", "content": "hi"}]},
    )
    await adapter.artifact_store.purge_scope(scope_type="namespace", scope_id="ns_1")
    await adapter.actor_callbacks.emit(event_type="thread.turn_ended", payload={"thread_id": "t"})

    assert len(owned_clients) == 4
    assert all(not c.is_closed for c in owned_clients)

    await adapter.aclose()
    assert all(c.is_closed for c in owned_clients)
    # Second aclose() remains idempotent
    await adapter.aclose()

    # Verify fallback cleanup hooks (aclose, async close, sync close, sync shutdown)
    # and partial-failure handling (single exception vs ExceptionGroup).
    closed: list[str] = []

    class _AsyncAclose:
        def __init__(self, label: str, *, fail: bool = False) -> None:
            self._label = label
            self._fail = fail

        async def aclose(self) -> None:
            closed.append(self._label)
            if self._fail:
                raise RuntimeError(f"boom-{self._label}")

    class _AsyncClose:
        async def close(self) -> None:
            closed.append("async_close")

    class _SyncClose:
        def close(self) -> None:
            closed.append("sync_close")

    class _SyncShutdown:
        def shutdown(self) -> None:
            closed.append("sync_shutdown")

    single_fail_adapter = replace(
        adapter,
        admission=_AsyncAclose("admission"),  # type: ignore[arg-type]
        model_gateway=_AsyncAclose("model_gateway", fail=True),  # type: ignore[arg-type]
        artifact_store=_AsyncClose(),  # type: ignore[arg-type]
        actor_callbacks=_SyncClose(),  # type: ignore[arg-type]
        telemetry=_SyncShutdown(),  # type: ignore[arg-type]
    )
    with pytest.raises(RuntimeError, match="boom-model_gateway"):
        await single_fail_adapter.aclose()
    assert set(closed) == {
        "admission",
        "model_gateway",
        "async_close",
        "sync_close",
        "sync_shutdown",
    }

    closed.clear()
    multi_fail_adapter = replace(
        adapter,
        admission=_AsyncAclose("admission", fail=True),  # type: ignore[arg-type]
        model_gateway=_AsyncAclose("model_gateway", fail=True),  # type: ignore[arg-type]
        artifact_store=_AsyncClose(),  # type: ignore[arg-type]
        actor_callbacks=_SyncClose(),  # type: ignore[arg-type]
        telemetry=_SyncShutdown(),  # type: ignore[arg-type]
    )
    with pytest.raises(ExceptionGroup) as eg_info:
        await multi_fail_adapter.aclose()
    assert len(eg_info.value.exceptions) == 2
    assert set(closed) == {
        "admission",
        "model_gateway",
        "async_close",
        "sync_close",
        "sync_shutdown",
    }
