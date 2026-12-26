"""Built-in reference StandaloneAdapter and concrete SPI implementations (Design 08 §2).

Selected by default via ``KALY_INTEGRATION=standalone`` so Kaly runs
out of the box either standalone or paired with any host platform via
``KALY_ADMISSION_URL`` and ``KALY_CALLBACK_URL`` (D9). Optional custom SPI
overrides may also import and reuse individual components (e.g.
``DirectModelGateway``, ``S3ArtifactStore``, ``LocalFsArtifactStore``,
``OtelTelemetrySink``) without coupling to standalone manifest loading.

Security invariants (LD-6):
- ``FileAdmissionProvider`` rejects literal plaintext secrets (including nested
  mappings under credential keys) and resolves ``env://`` / ``file://``
  indirections strictly into in-memory ``ephemeral_credentials`` (excluded from
  ``runtime_config`` and ``config_hash``).
- ``DirectModelGateway`` never mutates ``os.environ`` and passes API keys only
  via per-request headers or explicit provider instances (never URL query strings).
- ``LocalFsArtifactStore`` and ``S3ArtifactStore`` enforce strict namespace
  isolation and never store binary payloads in PostgreSQL.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import os
import shutil
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import anyio
import httpx2
import yaml
from opentelemetry import trace as otel_trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from kaly.storage.ids import new_artifact_uri, new_id

from .plumbing import (
    CallbackDispatcher,
    KalyMetrics,
    ManagedAsyncClient,
    is_sensitive_key,
    parse_retry_after,
)
from .protocols import (
    ActorCallbackSink,
    AdmissionDeniedError,
    AdmissionProvider,
    AdmissionRequest,
    AdmissionResult,
    AdmissionTransientError,
    ArtifactStore,
    IntegrationAdapter,
    ModelStreamChunk,
    StreamingModelGateway,
    TelemetrySink,
    TombstoneScopeType,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Standalone Adapter Settings (isolated from core KalySettings)
# ---------------------------------------------------------------------------


class StandaloneAdapterSettings(BaseSettings):
    """Settings specific to Kaly's built-in config-driven adapter bundle (D9).

    Supports zero-package host integration via ``KALY_ADMISSION_URL`` and
    ``KALY_CALLBACK_URL``, falling back to ``FileAdmissionProvider`` when no
    admission URL is configured.
    """

    model_config = SettingsConfigDict(env_prefix="KALY_", extra="ignore")

    # Admission (HttpAdmissionProvider when admission_url is set, else FileAdmissionProvider)
    admission_url: str | None = None
    admission_token: SecretStr | None = None
    admission_timeout_seconds: float = Field(default=10.0, gt=0)
    manifest_path: str | None = None
    profile_manifest_path: str | None = None

    # ArtifactStore
    artifact_backend: Literal["local", "local_fs", "s3"] = "local_fs"
    data_dir: str = ".kaly-data"
    artifact_data_dir: str | None = None
    artifact_base_url: str = "http://127.0.0.1:8000"
    artifact_signing_secret: SecretStr | None = None
    artifact_url_ttl_seconds: int = Field(default=600, ge=1, le=86400)

    # S3 (used when artifact_backend == "s3")
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_prefix: str = "artifacts"

    # Webhook (callback_url/callback_secret preferred; webhook_url/webhook_secret accepted)
    callback_url: str | None = None
    callback_secret: SecretStr | None = None
    webhook_url: str | None = None
    webhook_secret: SecretStr | None = None


# ---------------------------------------------------------------------------
# 1. FileAdmissionProvider (LD-6 / LD-9)
# ---------------------------------------------------------------------------


def _resolve_secret_indirection(raw_value: Any, *, field_path: str) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise AdmissionDeniedError(
            403,
            f"Missing or invalid secret reference at '{field_path}'; use env:// or file://",
            details={"field": field_path},
        )
    if raw_value.startswith("env://"):
        var_name = raw_value.removeprefix("env://").strip()
        if not var_name:
            raise AdmissionDeniedError(
                403,
                f"Empty environment variable name in secret reference at '{field_path}'",
                details={"field": field_path},
            )
        resolved = os.environ.get(var_name)
        if not resolved:
            raise AdmissionDeniedError(
                403,
                f"Required environment secret '{var_name}' for '{field_path}' is unset or empty",
                details={"field": field_path, "env_var": var_name},
            )
        return resolved
    if raw_value.startswith("file://"):
        file_path_str = raw_value.removeprefix("file://")
        file_path = Path(file_path_str)
        try:
            content = file_path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise AdmissionDeniedError(
                403,
                f"Required secret file for '{field_path}' could not be read: {exc}",
                details={"field": field_path},
            ) from exc
        if not content:
            raise AdmissionDeniedError(
                403,
                f"Required secret file for '{field_path}' is empty",
                details={"field": field_path},
            )
        return content

    raise AdmissionDeniedError(
        403,
        f"Literal plaintext secret rejected at '{field_path}'; "
        "use env://VAR_NAME or file:///path indirection (LD-6)",
        details={"field": field_path},
    )


def _split_config_and_secrets(
    obj: Mapping[str, Any],
    *,
    prefix: str = "",
    in_secret_container: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Separate non-secret ``runtime_config`` from resolved in-memory ``ephemeral_credentials``.

    Any key matching ``is_sensitive_key(key)`` escalates
    ``in_secret_container=True`` for nested mappings/lists so plaintext values
    nested under a secret key (e.g. ``api_key: {"raw": "sk-..."}``) cannot
    bypass LD-6 validation and leak into ``runtime_config``.
    """
    clean: dict[str, Any] = {}
    creds: dict[str, Any] = {}

    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else key
        child_in_secret = in_secret_container or is_sensitive_key(key)
        value_is_indirection = isinstance(value, str) and value.startswith(("env://", "file://"))

        if isinstance(value, Mapping):
            sub_clean, sub_creds = _split_config_and_secrets(
                value, prefix=path, in_secret_container=child_in_secret
            )
            if not child_in_secret:
                clean[key] = sub_clean
            if sub_creds:
                creds[key] = sub_creds
        elif isinstance(value, list):
            clean_list: list[Any] = []
            creds_list: dict[str, Any] = {}
            for idx, item in enumerate(value):
                item_path = f"{path}[{idx}]"
                if isinstance(item, Mapping):
                    sc, sr = _split_config_and_secrets(
                        item, prefix=item_path, in_secret_container=child_in_secret
                    )
                    if not child_in_secret:
                        clean_list.append(sc)
                    if sr:
                        creds_list[str(idx)] = sr
                elif child_in_secret or (
                    isinstance(item, str) and item.startswith(("env://", "file://"))
                ):
                    creds_list[str(idx)] = _resolve_secret_indirection(item, field_path=item_path)
                else:
                    clean_list.append(copy.deepcopy(item))
            if not child_in_secret:
                clean[key] = clean_list
            if creds_list:
                creds[key] = creds_list
        elif child_in_secret or value_is_indirection:
            if value is None:
                continue
            creds[key] = _resolve_secret_indirection(value, field_path=path)
        else:
            clean[key] = copy.deepcopy(value)

    return clean, creds


def _canonical_config_hash(runtime_config: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        runtime_config,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _lookup_manifest_entry(
    catalog: Any,
    name: str,
    *,
    kind: str,
) -> dict[str, Any]:
    if not isinstance(catalog, Mapping) or name not in catalog:
        raise AdmissionDeniedError(
            404,
            f"Unknown {kind} '{name}' referenced in profile",
            details={kind: name},
        )
    entry = catalog[name]
    if not isinstance(entry, Mapping):
        raise AdmissionDeniedError(
            403,
            f"Manifest {kind} '{name}' must be a mapping",
            details={kind: name},
        )
    resolved = dict(entry)
    resolved.setdefault("name", name)
    return resolved


class FileAdmissionProvider(AdmissionProvider):
    """Declarative YAML/JSON manifest & inline-config ``AdmissionProvider`` (LD-6 / LD-9).

    Manifest top-level schema (all sections optional):
    - ``profiles``: mapping of ``profile_id -> profile_config`` (optional ``default`` entry)
    - ``providers``: mapping of named model provider definitions referenced by ``provider: <name>``
    - ``machine_profiles``: mapping referenced by ``machine_profile: <name>``
    - ``mcp_servers``: mapping referenced by ``mcp_servers: [<name>, ...]``

    Resolution precedence on ``admit(request)``:
    1. If ``request.profile_id`` is provided, loads that manifest profile (404 if
       missing) and shallow-merges ``request.inline_runtime_config`` on top if present.
    2. Otherwise if ``request.inline_runtime_config`` is provided, uses it directly.
    3. Otherwise falls back to ``profiles.default`` in the manifest (404 if absent).

    Hot-reloads the manifest file whenever ``st_mtime_ns`` or ``st_size`` changes,
    rejects literal plaintext secrets (HTTP 403), excludes all resolved secrets
    from ``runtime_config`` and ``config_hash``, and runs blocking file I/O in a
    worker thread via ``anyio.to_thread.run_sync``.
    """

    def __init__(
        self,
        manifest_path: str | Path | None = None,
        *,
        default_ttl_seconds: float = 900.0,
    ) -> None:
        self._manifest_path: Path | None = Path(manifest_path) if manifest_path else None
        self._default_ttl_seconds = default_ttl_seconds
        self._cached_mtime_ns: int | None = None
        self._cached_size: int | None = None
        self._cached_manifest: dict[str, Any] | None = None

    def _load_manifest(self) -> dict[str, Any]:
        if self._manifest_path is None:
            return {}
        try:
            stat = self._manifest_path.stat()
        except OSError as exc:
            raise AdmissionDeniedError(
                404,
                f"Admission manifest '{self._manifest_path}' not found: {exc}",
            ) from exc

        if (
            self._cached_manifest is not None
            and self._cached_mtime_ns == stat.st_mtime_ns
            and self._cached_size == stat.st_size
        ):
            return self._cached_manifest

        raw_text = self._manifest_path.read_text(encoding="utf-8")
        if self._manifest_path.suffix.lower() == ".json":
            loaded = json.loads(raw_text)
        else:
            loaded = yaml.safe_load(raw_text)
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise AdmissionDeniedError(
                403, f"Admission manifest '{self._manifest_path}' must be a mapping"
            )
        self._cached_manifest = loaded
        self._cached_mtime_ns = stat.st_mtime_ns
        self._cached_size = stat.st_size
        return self._cached_manifest

    def _expand_manifest_references(
        self, config: Mapping[str, Any], manifest: Mapping[str, Any]
    ) -> dict[str, Any]:
        expanded = dict(config)
        if isinstance(expanded.get("provider"), str):
            expanded["provider"] = _lookup_manifest_entry(
                manifest.get("providers"), expanded["provider"], kind="provider"
            )
        if isinstance(expanded.get("machine_profile"), str):
            expanded["machine_profile"] = _lookup_manifest_entry(
                manifest.get("machine_profiles"),
                expanded["machine_profile"],
                kind="machine_profile",
            )
        if isinstance(expanded.get("mcp_servers"), list):
            resolved_mcp: dict[str, Any] = {}
            for item in expanded["mcp_servers"]:
                if isinstance(item, str):
                    resolved_mcp[item] = _lookup_manifest_entry(
                        manifest.get("mcp_servers"), item, kind="mcp_server"
                    )
                elif isinstance(item, Mapping):
                    name = str(item.get("name") or f"server_{len(resolved_mcp)}")
                    resolved_mcp[name] = dict(item)
            expanded["mcp_servers"] = resolved_mcp
        return expanded

    def _admit_sync(self, request: AdmissionRequest) -> AdmissionResult:
        manifest = self._load_manifest()
        raw_profiles = manifest.get("profiles")
        profiles: Mapping[str, Any] = raw_profiles if isinstance(raw_profiles, Mapping) else {}

        assembled: dict[str, Any]
        if request.profile_id is not None:
            if request.profile_id not in profiles:
                raise AdmissionDeniedError(
                    404,
                    f"Unknown profile_id '{request.profile_id}'",
                    details={"profile_id": request.profile_id},
                )
            profile_entry = profiles[request.profile_id]
            if not isinstance(profile_entry, Mapping):
                raise AdmissionDeniedError(
                    403, f"Profile '{request.profile_id}' must be a mapping"
                )
            assembled = dict(profile_entry)
            if request.inline_runtime_config is not None:
                assembled.update(request.inline_runtime_config)
        elif request.inline_runtime_config is not None:
            assembled = dict(request.inline_runtime_config)
        elif "default" in profiles:
            default_profile = profiles["default"]
            if not isinstance(default_profile, Mapping):
                raise AdmissionDeniedError(403, "Default profile must be a mapping")
            assembled = dict(default_profile)
        else:
            raise AdmissionDeniedError(
                404,
                "No profile_id, default profile, or inline_runtime_config available for admission",
                details={"thread_id": request.thread_id},
            )

        expanded = self._expand_manifest_references(assembled, manifest)
        sanitized_config, creds = _split_config_and_secrets(expanded)

        # Convenience top-level api_key alias for primary provider credential consumers.
        provider_creds = creds.get("provider")
        if (
            isinstance(provider_creds, Mapping)
            and "api_key" in provider_creds
            and "api_key" not in creds
        ):
            creds["api_key"] = provider_creds["api_key"]

        ttl_seconds = float(
            sanitized_config.get("credential_ttl_seconds", self._default_ttl_seconds)
        )
        snapshot_ref = sanitized_config.get("snapshot_ref")
        if snapshot_ref is None and isinstance(sanitized_config.get("machine_profile"), Mapping):
            snapshot_ref = sanitized_config["machine_profile"].get("snapshot_ref")

        return AdmissionResult(
            config_hash=_canonical_config_hash(sanitized_config),
            runtime_config=sanitized_config,
            ephemeral_credentials=creds,
            expires_at_epoch=time.time() + ttl_seconds if ttl_seconds > 0 else None,
            snapshot_ref=str(snapshot_ref) if snapshot_ref is not None else None,
        )

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        """Resolve effective Turn ``runtime_config``, ``config_hash``, and in-memory secrets."""
        return await anyio.to_thread.run_sync(self._admit_sync, request)


# ---------------------------------------------------------------------------
# 2. DirectModelGateway (OpenAI / OpenAI-Compatible, Anthropic, Gemini)
# ---------------------------------------------------------------------------

_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"


class HttpAdmissionProvider(AdmissionProvider):
    """Config-driven HTTP ``AdmissionProvider`` calling a host wake-admission endpoint (D9).

    Maps HTTP ``401/403/404`` strictly to ``AdmissionDeniedError`` (permanent
    denial) and HTTP ``429/5xx`` or transport/timeout errors to
    ``AdmissionTransientError`` (retryable backoff).
    """

    def __init__(
        self,
        *,
        admission_url: str,
        admission_token: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        clean_url = admission_url.strip()
        if not clean_url:
            raise ValueError("admission_url must be a non-empty URL")
        self._url = clean_url
        self._token = (
            admission_token.strip()
            if admission_token and admission_token.strip()
            else None
        )
        self._timeout = timeout_seconds
        self._managed_client = ManagedAsyncClient(
            client=client, timeout=httpx2.Timeout(timeout_seconds)
        )

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        """Invoke the host wake-admission HTTP endpoint and return ``AdmissionResult``."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
            headers["X-Kaly-Admission-Token"] = self._token

        body: dict[str, Any] = {
            "namespace": request.namespace,
            "resource_group_id": request.resource_group_id,
            "thread_id": request.thread_id,
            "profile_id": request.profile_id,
            "last_config_hash": request.last_config_hash,
            "purpose": request.purpose,
        }
        if request.inline_runtime_config is not None:
            body["inline_runtime_config"] = dict(request.inline_runtime_config)

        http_client = self._managed_client.get()
        try:
            resp = await http_client.post(
                self._url,
                json=body,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx2.TimeoutException as exc:
            raise AdmissionTransientError(
                504,
                f"Admission request timed out: {exc}",
            ) from exc
        except httpx2.HTTPError as exc:
            raise AdmissionTransientError(
                503,
                f"Admission transport error: {exc}",
            ) from exc

        if resp.status_code in (401, 403, 404):
            reason = f"admission_http_{resp.status_code}"
            details: dict[str, Any] = {}
            try:
                err_data = resp.json()
                if isinstance(err_data, dict):
                    reason = str(
                        err_data.get("reason")
                        or err_data.get("detail")
                        or err_data.get("code")
                        or reason
                    )
                    details = dict(err_data)
            except Exception:
                pass
            raise AdmissionDeniedError(resp.status_code, reason, details=details)

        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            raise AdmissionTransientError(
                resp.status_code,
                f"Admission upstream status {resp.status_code}",
                retry_after_seconds=retry_after,
            )

        if resp.status_code < 200 or resp.status_code >= 300:
            raise AdmissionDeniedError(
                resp.status_code,
                f"Unexpected admission status {resp.status_code}",
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise AdmissionTransientError(
                502,
                f"Invalid JSON in admission response: {exc}",
            ) from exc
        if not isinstance(data, dict):
            raise AdmissionTransientError(502, "Admission response must be a JSON object")

        runtime_config = data.get("runtime_config")
        if not isinstance(runtime_config, dict):
            raise AdmissionTransientError(502, "Admission response missing runtime_config object")

        raw_hash = data.get("config_hash")
        config_hash = (
            raw_hash.strip()
            if isinstance(raw_hash, str) and raw_hash.strip()
            else _canonical_config_hash(runtime_config)
        )
        raw_creds = data.get("ephemeral_credentials")
        credentials = dict(raw_creds) if isinstance(raw_creds, dict) else {}
        expires_raw = data.get("expires_at_epoch")
        expires_at = float(expires_raw) if isinstance(expires_raw, (int, float)) else None
        snapshot_ref = (
            data["snapshot_ref"]
            if isinstance(data.get("snapshot_ref"), str) and data["snapshot_ref"].strip()
            else None
        )
        return AdmissionResult(
            config_hash=config_hash,
            runtime_config=runtime_config,
            ephemeral_credentials=credentials,
            expires_at_epoch=expires_at,
            snapshot_ref=snapshot_ref,
        )

    async def aclose(self) -> None:
        """Close the managed HTTP connection pool."""
        await self._managed_client.aclose()


def _extract_api_key(credentials: Mapping[str, Any]) -> str:
    direct = credentials.get("api_key") or credentials.get("token")
    if isinstance(direct, str) and direct:
        return direct
    provider_block = credentials.get("provider")
    if isinstance(provider_block, Mapping):
        nested = provider_block.get("api_key") or provider_block.get("token")
        if isinstance(nested, str) and nested:
            return nested
    raise ValueError("Missing ephemeral api_key in credentials")


def _resolve_provider_type(provider_config: Mapping[str, Any]) -> str:
    raw = str(provider_config.get("type") or provider_config.get("provider") or "openai")
    return raw.strip().lower()


def _parse_usage(raw_usage: Mapping[str, Any] | None) -> dict[str, int]:
    if not isinstance(raw_usage, Mapping):
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    input_tokens = int(
        raw_usage.get("input_tokens")
        or raw_usage.get("prompt_tokens")
        or raw_usage.get("promptTokenCount")
        or 0
    )
    output_tokens = int(
        raw_usage.get("output_tokens")
        or raw_usage.get("completion_tokens")
        or raw_usage.get("candidatesTokenCount")
        or 0
    )
    total_tokens = int(
        raw_usage.get("total_tokens")
        or raw_usage.get("totalTokenCount")
        or (input_tokens + output_tokens)
    )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


async def _iter_sse_json_events(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str | None, Any]]:
    """Parse SSE text lines into ``(event_name, parsed_json_or_done)`` pairs."""
    event_name: str | None = None
    data_lines: list[str] = []

    async for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            if data_lines:
                payload_str = "\n".join(data_lines).strip()
                data_lines = []
                if payload_str == "[DONE]":
                    yield event_name, "[DONE]"
                    event_name = None
                    continue
                try:
                    yield event_name, json.loads(payload_str)
                except json.JSONDecodeError:
                    logger.warning("Skipping non-JSON SSE data frame")
            event_name = None
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line.removeprefix("event:").strip()
        elif line.startswith("data:"):
            data_lines.append(line.removeprefix("data:").lstrip())

    if data_lines:
        payload_str = "\n".join(data_lines).strip()
        if payload_str == "[DONE]":
            yield event_name, "[DONE]"
        else:
            try:
                yield event_name, json.loads(payload_str)
            except json.JSONDecodeError:
                pass


class DirectModelGateway(StreamingModelGateway):
    """Direct HTTP + ``pydantic-ai`` ModelGateway parameterized by ephemeral credentials.

    Supports ``openai`` / ``openai_compatible`` (unified ``base_url``-parameterized
    OpenAI wire handler), ``anthropic``, and ``gemini`` / ``google`` providers.

    Wire contract:
    - ``payload`` uses each provider's native request body shape (e.g. OpenAI
      ``messages``, Anthropic ``messages``/``max_tokens``, Gemini ``contents``).
    - ``invoke()`` returns ``{"content": str, "tool_calls": list[dict],
      "usage": {"input_tokens", "output_tokens", "total_tokens"},
      "finish_reason": str | None, "raw": dict}``. Note that ``tool_calls[].arguments``
      preserves the provider's native representation (raw JSON string on OpenAI
      vs parsed ``dict`` on Anthropic and Gemini).
    - Call ``await close()`` on shutdown when constructed without an external
      ``httpx2.AsyncClient`` to release pooled connections.
    """

    def __init__(
        self,
        *,
        client: httpx2.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx2.Timeout(timeout_seconds, connect=10.0),
        )

    async def close(self) -> None:
        """Close the internal HTTP client if owned by this gateway."""
        await self._http.aclose()

    @staticmethod
    def build_pydantic_ai_model(
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> Any:
        """Instantiate a ``pydantic_ai`` model bound strictly to ephemeral credentials.

        Returns an ``OpenAIChatModel`` (for ``openai`` / ``openai_compatible``),
        ``AnthropicModel`` (for ``anthropic``), or ``GoogleModel`` (for
        ``gemini`` / ``google``) without mutating ``os.environ``.
        """
        provider_type = _resolve_provider_type(provider_config)
        api_key = _extract_api_key(credentials)
        model_name = str(provider_config.get("model") or "")
        if not model_name:
            raise ValueError("provider_config must specify a non-empty 'model'")
        base_url_raw = provider_config.get("base_url")
        base_url = str(base_url_raw) if base_url_raw else None

        if provider_type in ("openai", "openai_compatible"):
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai import OpenAIProvider

            return OpenAIChatModel(
                model_name,
                provider=OpenAIProvider(base_url=base_url, api_key=api_key),
            )
        if provider_type == "anthropic":
            from pydantic_ai.models.anthropic import AnthropicModel
            from pydantic_ai.providers.anthropic import AnthropicProvider

            return AnthropicModel(
                model_name,
                provider=AnthropicProvider(api_key=api_key, base_url=base_url),
            )
        if provider_type in ("gemini", "google"):
            from pydantic_ai.models.google import GoogleModel
            from pydantic_ai.providers.google import GoogleProvider

            return GoogleModel(
                model_name,
                provider=GoogleProvider(api_key=api_key, base_url=base_url),
            )
        raise ValueError(f"Unsupported provider type '{provider_type}'")

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Execute a non-streaming LLM call and return a normalized response mapping."""
        provider_type = _resolve_provider_type(provider_config)
        api_key = _extract_api_key(credentials)
        if provider_type in ("openai", "openai_compatible"):
            return await self._invoke_openai(provider_config, api_key, payload)
        if provider_type == "anthropic":
            return await self._invoke_anthropic(provider_config, api_key, payload)
        if provider_type in ("gemini", "google"):
            return await self._invoke_gemini(provider_config, api_key, payload)
        raise ValueError(f"Unsupported provider type '{provider_type}'")

    async def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        """Execute a streaming SSE LLM call yielding normalized ``ModelStreamChunk`` items."""
        provider_type = _resolve_provider_type(provider_config)
        api_key = _extract_api_key(credentials)
        if provider_type in ("openai", "openai_compatible"):
            async for chunk in self._stream_openai(provider_config, api_key, payload):
                yield chunk
            return
        if provider_type == "anthropic":
            async for chunk in self._stream_anthropic(provider_config, api_key, payload):
                yield chunk
            return
        if provider_type in ("gemini", "google"):
            async for chunk in self._stream_gemini(provider_config, api_key, payload):
                yield chunk
            return
        raise ValueError(f"Unsupported provider type '{provider_type}'")

    # --- OpenAI / OpenAI-Compatible wire handler ---

    def _openai_request_spec(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base_url = str(provider_config.get("base_url") or _DEFAULT_OPENAI_BASE_URL).rstrip("/")
        url = (
            base_url
            if base_url.endswith("/chat/completions")
            else f"{base_url}/chat/completions"
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        body = dict(payload)
        if "model" not in body and provider_config.get("model"):
            body["model"] = provider_config["model"]
        body["stream"] = stream
        if stream:
            body.setdefault("stream_options", {"include_usage": True})
        return url, headers, body

    async def _invoke_openai(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        url, headers, body = self._openai_request_spec(
            provider_config, api_key, payload, stream=False
        )
        resp = await self._http.get().post(url, headers=headers, json=body)
        resp.raise_for_status()
        raw = resp.json()
        choices = raw.get("choices") or []
        first = choices[0] if choices else {}
        message = first.get("message") or {}
        tool_calls: list[dict[str, Any]] = []
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function") or {}
            tool_calls.append(
                {
                    "id": tc.get("id"),
                    "name": fn.get("name"),
                    "arguments": fn.get("arguments"),
                }
            )
        return {
            "content": message.get("content") or "",
            "thinking": message.get("reasoning_content") or None,
            "tool_calls": tool_calls,
            "usage": _parse_usage(raw.get("usage")),
            "finish_reason": first.get("finish_reason"),
            "raw": raw,
        }

    async def _stream_openai(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        url, headers, body = self._openai_request_spec(
            provider_config, api_key, payload, stream=True
        )
        finish_reason: str | None = None
        async with self._http.get().stream("POST", url, headers=headers, json=body) as resp:
            resp.raise_for_status()
            async for _, data in _iter_sse_json_events(resp.aiter_lines()):
                if data == "[DONE]":
                    break
                if not isinstance(data, Mapping):
                    continue
                if data.get("usage"):
                    yield ModelStreamChunk(
                        kind="usage",
                        usage=_parse_usage(data.get("usage")),
                        raw=data,
                    )
                for choice in data.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    if delta.get("reasoning_content"):
                        yield ModelStreamChunk(
                            kind="thinking_delta",
                            text=str(delta["reasoning_content"]),
                            raw=data,
                        )
                    if delta.get("content"):
                        yield ModelStreamChunk(
                            kind="text_delta",
                            text=str(delta["content"]),
                            raw=data,
                        )
                    for tc in delta.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        yield ModelStreamChunk(
                            kind="tool_call_delta",
                            tool_call_id=tc.get("id"),
                            tool_name=fn.get("name"),
                            arguments_delta=fn.get("arguments"),
                            tool_call_index=tc.get("index"),
                            raw=data,
                        )
        yield ModelStreamChunk(kind="done", finish_reason=finish_reason)

    # --- Anthropic wire handler ---

    def _anthropic_request_spec(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base_url = str(provider_config.get("base_url") or _DEFAULT_ANTHROPIC_BASE_URL).rstrip("/")
        url = base_url if base_url.endswith("/v1/messages") else f"{base_url}/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": str(provider_config.get("anthropic_version") or "2023-06-01"),
            "Content-Type": "application/json",
        }
        body = dict(payload)
        if "model" not in body and provider_config.get("model"):
            body["model"] = provider_config["model"]
        body.setdefault("max_tokens", int(provider_config.get("max_tokens", 4096)))
        body["stream"] = stream
        return url, headers, body

    async def _invoke_anthropic(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        url, headers, body = self._anthropic_request_spec(
            provider_config, api_key, payload, stream=False
        )
        resp = await self._http.get().post(url, headers=headers, json=body)
        resp.raise_for_status()
        raw = resp.json()
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thought_signature: str | None = None
        tool_calls: list[dict[str, Any]] = []
        for block in raw.get("content") or []:
            btype = block.get("type")
            if btype == "thinking":
                if block.get("thinking"):
                    thinking_parts.append(str(block["thinking"]))
                if block.get("signature"):
                    thought_signature = str(block["signature"])
            elif btype == "text" and block.get("text"):
                text_parts.append(str(block["text"]))
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "arguments": block.get("input"),
                    }
                )
        return {
            "content": "".join(text_parts),
            "thinking": "".join(thinking_parts) or None,
            "thought_signature": thought_signature,
            "tool_calls": tool_calls,
            "usage": _parse_usage(raw.get("usage")),
            "finish_reason": raw.get("stop_reason"),
            "raw": raw,
        }

    async def _stream_anthropic(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        url, headers, body = self._anthropic_request_spec(
            provider_config, api_key, payload, stream=True
        )
        finish_reason: str | None = None
        input_tokens = 0
        output_tokens = 0
        async with self._http.get().stream("POST", url, headers=headers, json=body) as resp:
            resp.raise_for_status()
            async for event_name, data in _iter_sse_json_events(resp.aiter_lines()):
                if not isinstance(data, Mapping):
                    continue
                ev = str(data.get("type") or event_name or "")
                if ev == "message_start":
                    msg_usage = (data.get("message") or {}).get("usage") or {}
                    input_tokens = int(msg_usage.get("input_tokens") or 0)
                elif ev == "content_block_start":
                    block = data.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        yield ModelStreamChunk(
                            kind="tool_call_delta",
                            tool_call_id=block.get("id"),
                            tool_name=block.get("name"),
                            arguments_delta="",
                            tool_call_index=data.get("index"),
                            raw=data,
                        )
                elif ev == "content_block_delta":
                    delta = data.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta" and delta.get("text"):
                        yield ModelStreamChunk(
                            kind="text_delta", text=str(delta["text"]), raw=data
                        )
                    elif dtype == "thinking_delta" and delta.get("thinking"):
                        yield ModelStreamChunk(
                            kind="thinking_delta", text=str(delta["thinking"]), raw=data
                        )
                    elif dtype == "signature_delta" and delta.get("signature"):
                        yield ModelStreamChunk(
                            kind="thinking_delta",
                            text=None,
                            thought_signature=str(delta["signature"]),
                            raw=data,
                        )
                    elif dtype == "input_json_delta" and delta.get("partial_json") is not None:
                        yield ModelStreamChunk(
                            kind="tool_call_delta",
                            arguments_delta=str(delta["partial_json"]),
                            tool_call_index=data.get("index"),
                            raw=data,
                        )
                elif ev == "message_delta":
                    delta = data.get("delta") or {}
                    if delta.get("stop_reason"):
                        finish_reason = str(delta["stop_reason"])
                    delta_usage = data.get("usage") or {}
                    if delta_usage:
                        output_tokens = int(delta_usage.get("output_tokens") or output_tokens)
                        yield ModelStreamChunk(
                            kind="usage",
                            usage={
                                "input_tokens": input_tokens,
                                "output_tokens": output_tokens,
                                "total_tokens": input_tokens + output_tokens,
                            },
                            raw=data,
                        )
                elif ev == "message_stop":
                    break
        yield ModelStreamChunk(kind="done", finish_reason=finish_reason)

    # --- Gemini / Google wire handler ---

    def _gemini_request_spec(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base_url = str(provider_config.get("base_url") or _DEFAULT_GEMINI_BASE_URL).rstrip("/")
        model = str(payload.get("model") or provider_config.get("model") or "")
        if not model:
            raise ValueError("Gemini invocation requires 'model' in provider_config or payload")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{base_url}/v1beta/models/{model}:{action}"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        body = {k: v for k, v in payload.items() if k != "model"}
        return url, headers, body

    async def _invoke_gemini(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        url, headers, body = self._gemini_request_spec(
            provider_config, api_key, payload, stream=False
        )
        resp = await self._http.get().post(url, headers=headers, json=body)
        resp.raise_for_status()
        raw = resp.json()
        candidates = raw.get("candidates") or []
        first = candidates[0] if candidates else {}
        parts = (first.get("content") or {}).get("parts") or []
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thought_signature: str | None = None
        tool_calls: list[dict[str, Any]] = []
        for idx, part in enumerate(parts):
            if part.get("thought"):
                if part.get("text"):
                    thinking_parts.append(str(part["text"]))
                if part.get("thoughtSignature"):
                    thought_signature = str(part["thoughtSignature"])
                continue
            if "functionCall" in part:
                fc = part["functionCall"] or {}
                call_entry: dict[str, Any] = {
                    "id": fc.get("id") or f"call_{idx}",
                    "name": fc.get("name"),
                    "arguments": fc.get("args") or {},
                }
                if part.get("thoughtSignature"):
                    call_entry["thought_signature"] = str(part["thoughtSignature"])
                tool_calls.append(call_entry)
            else:
                if "text" in part and part["text"]:
                    text_parts.append(str(part["text"]))
                if part.get("thoughtSignature"):
                    thought_signature = str(part["thoughtSignature"])
        return {
            "content": "".join(text_parts),
            "thinking": "".join(thinking_parts) or None,
            "thought_signature": thought_signature,
            "tool_calls": tool_calls,
            "usage": _parse_usage(raw.get("usageMetadata")),
            "finish_reason": first.get("finishReason"),
            "raw": raw,
        }

    async def _stream_gemini(
        self,
        provider_config: Mapping[str, Any],
        api_key: str,
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        url, headers, body = self._gemini_request_spec(
            provider_config, api_key, payload, stream=True
        )
        finish_reason: str | None = None
        # Track tool call slots monotonically across SSE frames so multiple
        # functionCall parts emitted in separate chunks do not collide on slot 0.
        tool_call_counter = 0
        async with self._http.get().stream("POST", url, headers=headers, json=body) as resp:
            resp.raise_for_status()
            async for _, data in _iter_sse_json_events(resp.aiter_lines()):
                if not isinstance(data, Mapping):
                    continue
                for candidate in data.get("candidates") or []:
                    if candidate.get("finishReason"):
                        finish_reason = str(candidate["finishReason"])
                    parts = (candidate.get("content") or {}).get("parts") or []
                    for part in parts:
                        part_sig = (
                            str(part["thoughtSignature"])
                            if part.get("thoughtSignature")
                            else None
                        )
                        if part.get("thought") and (part.get("text") or part_sig):
                            yield ModelStreamChunk(
                                kind="thinking_delta",
                                text=str(part["text"]) if part.get("text") else None,
                                thought_signature=part_sig,
                                raw=data,
                            )
                        elif "functionCall" in part:
                            fc = part["functionCall"] or {}
                            slot_idx = tool_call_counter
                            tool_call_counter += 1
                            yield ModelStreamChunk(
                                kind="tool_call_delta",
                                tool_call_id=fc.get("id") or f"call_{slot_idx}",
                                tool_name=fc.get("name"),
                                arguments_delta=json.dumps(
                                    fc.get("args") or {}, sort_keys=True, separators=(",", ":")
                                ),
                                tool_call_index=slot_idx,
                                thought_signature=part_sig,
                                raw=data,
                            )
                        elif part.get("text") or part_sig:
                            yield ModelStreamChunk(
                                kind="text_delta",
                                text=str(part["text"]) if part.get("text") else None,
                                thought_signature=part_sig,
                                raw=data,
                            )
                if data.get("usageMetadata"):
                    yield ModelStreamChunk(
                        kind="usage",
                        usage=_parse_usage(data.get("usageMetadata")),
                        raw=data,
                    )
        yield ModelStreamChunk(kind="done", finish_reason=finish_reason)


# ---------------------------------------------------------------------------
# 3. LocalFsArtifactStore & S3ArtifactStore
# ---------------------------------------------------------------------------

_ARTIFACT_SCHEME = "artifact://"


def _validate_path_segment(value: str, field_name: str) -> str:
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value.startswith(".purging-")
    ):
        raise ValueError(f"Invalid path segment for {field_name}: {value!r}")
    return value


def _parse_artifact_id(artifact_uri: str) -> str:
    if not artifact_uri.startswith(_ARTIFACT_SCHEME):
        raise ValueError(f"Invalid artifact URI {artifact_uri!r}; expected 'artifact://<id>'")
    artifact_id = artifact_uri.removeprefix(_ARTIFACT_SCHEME)
    return _validate_path_segment(artifact_id, "artifact_id")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def _atomic_write_bytes(target: Path, payload: bytes, *, prefix: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=prefix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class LocalFsArtifactStore(ArtifactStore):
    """Single-node filesystem ``ArtifactStore`` with HMAC-signed short-lived blob tokens.

    Stores immutable blobs and co-located ``<artifact_id>.meta.json`` directly
    under ``<data_dir>/artifacts/<namespace>/<resource_group_id>/`` with no
    separate out-of-band index, enforcing strict path-segment and namespace
    isolation.

    If ``signing_secret`` is omitted, an ephemeral per-process random secret is
    generated; tokens issued with an ephemeral secret are invalidated across
    process restarts and cannot be verified by other processes.
    """

    def __init__(
        self,
        *,
        data_dir: str | Path = ".kaly-data",
        base_url: str = "http://127.0.0.1:8000",
        signing_secret: str | None = None,
        url_ttl_seconds: int = 600,
    ) -> None:
        self._root = Path(data_dir).resolve() / "artifacts"
        self._base_url = base_url.rstrip("/")
        self._signing_secret = signing_secret or os.urandom(32).hex()
        self._url_ttl_seconds = url_ttl_seconds

    @property
    def root_dir(self) -> Path:
        """Resolved root directory containing ``<namespace>/<resource_group_id>/`` trees."""
        return self._root

    def _hmac_hex(self, encoded_payload: str) -> str:
        return hmac.new(
            self._signing_secret.encode("utf-8"),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    def _safe_blob_path(self, namespace: str, resource_group_id: str, artifact_id: str) -> Path:
        ns = _validate_path_segment(namespace, "namespace")
        rg = _validate_path_segment(resource_group_id, "resource_group_id")
        aid = _validate_path_segment(artifact_id, "artifact_id")
        target = (self._root / ns / rg / aid).resolve()
        if not target.is_relative_to(self._root):
            raise ValueError("Resolved artifact path escapes artifact root")
        return target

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
        """Issue an HMAC-SHA256 signed URL-safe token for ``/v3/artifacts/blob/{token}``."""
        _validate_path_segment(namespace, "namespace")
        _validate_path_segment(resource_group_id, "resource_group_id")
        _validate_path_segment(artifact_id, "artifact_id")
        now = time.time() if now_epoch is None else now_epoch
        ttl = self._url_ttl_seconds if ttl_seconds is None else ttl_seconds
        claims: dict[str, Any] = {
            "act": action,
            "ns": namespace,
            "rg": resource_group_id,
            "id": artifact_id,
            "exp": int(now + ttl),
        }
        if filename is not None:
            claims["fn"] = filename
        if mime is not None:
            claims["mime"] = mime
        encoded_payload = _b64url_encode(
            json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        return f"{encoded_payload}.{self._hmac_hex(encoded_payload)}"

    def verify_blob_token(
        self,
        token: str,
        *,
        expected_action: Literal["upload", "download"] | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Verify HMAC signature, expiration, action, and path-segment safety of a blob token.

        Returns the validated claims dictionary containing keys:
        - ``"act"``: ``"upload"`` or ``"download"``
        - ``"ns"``: validated ``namespace`` segment
        - ``"rg"``: validated ``resource_group_id`` segment
        - ``"id"``: validated ``artifact_id`` segment
        - ``"exp"``: Unix epoch expiration timestamp (int)
        - optional ``"fn"`` (filename) and ``"mime"`` (MIME type)
        """
        if "." not in token:
            raise ValueError("Malformed artifact blob token")
        encoded_payload, provided_sig = token.rsplit(".", 1)
        expected_sig = self._hmac_hex(encoded_payload)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ValueError("Invalid artifact blob token signature")
        try:
            claims = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
        except Exception as exc:
            raise ValueError("Malformed artifact blob token payload") from exc
        if not isinstance(claims, dict):
            raise ValueError("Invalid artifact blob token claims")

        now = time.time() if now_epoch is None else now_epoch
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or now > exp:
            raise ValueError("Artifact blob token has expired")

        action = claims.get("act")
        if action not in ("upload", "download"):
            raise ValueError("Invalid artifact blob token action")
        if expected_action is not None and action != expected_action:
            raise ValueError(
                f"Artifact blob token action mismatch: expected '{expected_action}', got '{action}'"
            )

        _validate_path_segment(str(claims.get("ns") or ""), "namespace")
        _validate_path_segment(str(claims.get("rg") or ""), "resource_group_id")
        _validate_path_segment(str(claims.get("id") or ""), "artifact_id")
        return claims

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
        """Atomically persist an immutable blob and co-located ``.meta.json`` sidecar."""
        blob_path = self._safe_blob_path(namespace, resource_group_id, artifact_id)
        meta_path = blob_path.with_name(f"{blob_path.name}.meta.json")
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        if blob_path.exists():
            raise FileExistsError(f"Artifact '{artifact_id}' is immutable and already exists")

        digest = hashlib.sha256(data).hexdigest()
        meta: dict[str, Any] = {
            "artifact_uri": f"{_ARTIFACT_SCHEME}{artifact_id}",
            "artifact_id": artifact_id,
            "namespace": namespace,
            "resource_group_id": resource_group_id,
            "filename": filename,
            "mime": mime,
            "size": len(data),
            "sha256": digest,
            "created_at": datetime.now(UTC).isoformat(),
        }
        _atomic_write_bytes(blob_path, data, prefix=".tmp-blob-")
        meta_bytes = json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
        _atomic_write_bytes(meta_path, meta_bytes, prefix=".tmp-meta-")
        return meta

    def _locate_blob_in_namespace(self, namespace: str, artifact_id: str) -> tuple[str, Path]:
        ns = _validate_path_segment(namespace, "namespace")
        aid = _validate_path_segment(artifact_id, "artifact_id")
        ns_dir = (self._root / ns).resolve()
        if not ns_dir.is_relative_to(self._root) or not ns_dir.is_dir():
            raise FileNotFoundError(f"Artifact '{aid}' not found in namespace '{ns}'")
        for rg_dir in sorted(ns_dir.iterdir()):
            if not rg_dir.is_dir() or rg_dir.name.startswith(".purging-"):
                continue
            candidate = (rg_dir / aid).resolve()
            if candidate.is_relative_to(ns_dir) and candidate.is_file():
                return rg_dir.name, candidate
        raise FileNotFoundError(f"Artifact '{aid}' not found in namespace '{ns}'")

    def read_blob(self, *, namespace: str, artifact_uri: str) -> tuple[bytes, dict[str, Any]]:
        """Read blob bytes and co-located metadata strictly within ``namespace``."""
        artifact_id = _parse_artifact_id(artifact_uri)
        rg_id, blob_path = self._locate_blob_in_namespace(namespace, artifact_id)
        data = blob_path.read_bytes()
        meta_path = blob_path.with_name(f"{blob_path.name}.meta.json")
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        else:
            meta = {
                "artifact_uri": artifact_uri,
                "artifact_id": artifact_id,
                "namespace": namespace,
                "resource_group_id": rg_id,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        return data, meta

    async def issue_upload_url(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        filename: str,
        mime: str,
    ) -> Mapping[str, str]:
        """Issue an immutable ``artifact://`` URI and signed short-lived upload URL."""
        _validate_path_segment(namespace, "namespace")
        _validate_path_segment(resource_group_id, "resource_group_id")
        artifact_uri = new_artifact_uri()
        artifact_id = _parse_artifact_id(artifact_uri)
        token = self.sign_blob_token(
            action="upload",
            namespace=namespace,
            resource_group_id=resource_group_id,
            artifact_id=artifact_id,
            filename=filename,
            mime=mime,
        )
        return {
            "artifact_uri": artifact_uri,
            "upload_url": f"{self._base_url}/v3/artifacts/blob/{token}",
            "method": "PUT",
            "token": token,
        }

    def _issue_download_url_sync(self, namespace: str, artifact_uri: str) -> str:
        artifact_id = _parse_artifact_id(artifact_uri)
        rg_id, blob_path = self._locate_blob_in_namespace(namespace, artifact_id)
        filename: str | None = None
        mime: str | None = None
        meta_path = blob_path.with_name(f"{blob_path.name}.meta.json")
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            filename = meta.get("filename")
            mime = meta.get("mime")
        token = self.sign_blob_token(
            action="download",
            namespace=namespace,
            resource_group_id=rg_id,
            artifact_id=artifact_id,
            filename=filename,
            mime=mime,
        )
        return f"{self._base_url}/v3/artifacts/blob/{token}"

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        """Issue a signed short-lived download URL scoped strictly to ``namespace``."""
        return await anyio.to_thread.run_sync(
            self._issue_download_url_sync, namespace, artifact_uri
        )

    def _purge_scope_sync(self, scope_type: TombstoneScopeType, scope_id: str) -> None:
        sid = _validate_path_segment(scope_id, "scope_id")
        if not self._root.is_dir():
            return

        targets: list[Path] = []
        if scope_type == "namespace":
            ns_dir = (self._root / sid).resolve()
            if ns_dir.is_relative_to(self._root) and ns_dir.exists():
                targets.append(ns_dir)
        elif scope_type == "resource_group":
            for ns_dir in list(self._root.iterdir()):
                if not ns_dir.is_dir() or ns_dir.name.startswith(".purging-"):
                    continue
                rg_dir = (ns_dir / sid).resolve()
                if rg_dir.is_relative_to(ns_dir.resolve()) and rg_dir.exists():
                    targets.append(rg_dir)
        else:
            raise ValueError(f"Unsupported scope_type '{scope_type}'")

        for target in targets:
            staging = target.parent / f".purging-{new_id('tmp')}"
            try:
                os.replace(target, staging)
            except FileNotFoundError:
                continue
            shutil.rmtree(staging, ignore_errors=True)

    def _delete_blob_sync(
        self,
        *,
        namespace: str,
        artifact_uri: str,
        resource_group_id: str | None = None,
    ) -> bool:
        ns = _validate_path_segment(namespace, "namespace")
        artifact_id = _parse_artifact_id(artifact_uri)
        ns_dir = (self._root / ns).resolve()
        if not ns_dir.is_relative_to(self._root) or not ns_dir.is_dir():
            return False

        rg_dirs: list[Path] = []
        if resource_group_id:
            rg_seg = _validate_path_segment(resource_group_id, "resource_group_id")
            candidate = (ns_dir / rg_seg).resolve()
            if candidate.is_relative_to(ns_dir) and candidate.is_dir():
                rg_dirs.append(candidate)
        else:
            rg_dirs = [
                d.resolve()
                for d in ns_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".purging-")
            ]

        deleted = False
        for rg_dir in rg_dirs:
            blob_path = (rg_dir / artifact_id).resolve()
            meta_path = (rg_dir / f"{artifact_id}.meta.json").resolve()
            if not blob_path.is_relative_to(rg_dir):
                continue
            if blob_path.is_file():
                blob_path.unlink(missing_ok=True)
                deleted = True
            if meta_path.is_relative_to(rg_dir) and meta_path.is_file():
                meta_path.unlink(missing_ok=True)
                deleted = True
        return deleted

    async def delete_blob(
        self,
        *,
        namespace: str,
        artifact_uri: str,
        resource_group_id: str | None = None,
    ) -> bool:
        """Delete a single artifact blob scoped strictly to ``namespace`` (and optional RG)."""
        return await anyio.to_thread.run_sync(
            lambda: self._delete_blob_sync(
                namespace=namespace,
                artifact_uri=artifact_uri,
                resource_group_id=resource_group_id,
            )
        )

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        """Atomically rename-and-delete matching namespace or resource_group trees."""
        await anyio.to_thread.run_sync(self._purge_scope_sync, scope_type, scope_id)


# --- Pure-Python AWS SigV4 helpers for S3ArtifactStore ---


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _encode_s3_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/~-._")


def _canonical_query_string(params: Mapping[str, str]) -> str:
    items = sorted(
        (
            urllib.parse.quote(k, safe="~-._"),
            urllib.parse.quote(v, safe="~-._"),
        )
        for k, v in params.items()
    )
    return "&".join(f"{k}={v}" for k, v in items)


def _matches_rg_segment(key: str, rg_index: int, scope_id: str) -> bool:
    parts = key.split("/")
    return len(parts) > rg_index and parts[rg_index] == scope_id


def _format_sigv4_host(parsed: urllib.parse.ParseResult) -> str:
    """Format Host header omitting default HTTP/HTTPS ports to match ``httpx2`` wire headers."""
    hostname = parsed.hostname or ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = parsed.port
    default_port = 443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else None
    if port is not None and port != default_port:
        return f"{hostname}:{port}"
    return hostname


class S3ArtifactStore(ArtifactStore):
    """Pure-Python AWS SigV4 ``ArtifactStore`` supporting AWS S3, MinIO, R2, and GCS interop.

    Avoids ``boto3``/``botocore`` by generating standard ``AWS4-HMAC-SHA256``
    pre-signed ``PUT``/``GET`` URLs and issuing SigV4-signed ``ListObjectsV2``
    and ``DeleteObject`` requests over ``httpx2.AsyncClient``.

    Call ``await close()`` during shutdown when constructed without an external
    ``httpx2.AsyncClient`` to close the underlying HTTP connection pool.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        access_key_id: str,
        secret_access_key: str,
        endpoint_url: str | None = None,
        prefix: str = "artifacts",
        url_ttl_seconds: int = 600,
        max_cache_size: int = 4096,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("S3ArtifactStore requires a non-empty bucket name")
        self._bucket = bucket
        self._region = region
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._endpoint_url = endpoint_url.rstrip("/") if endpoint_url else None
        self._prefix_segments = tuple(p for p in prefix.strip("/").split("/") if p)
        self._prefix = "/".join(self._prefix_segments)
        self._url_ttl_seconds = url_ttl_seconds
        self._max_cache_size = max(1, max_cache_size)
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx2.Timeout(30.0, connect=5.0),
        )
        # Bounded LRU lookup cache mapping (namespace, artifact_id) -> S3 object key.
        self._key_cache: OrderedDict[tuple[str, str], str] = OrderedDict()

    async def close(self) -> None:
        """Close the internal HTTP client if owned by this store."""
        await self._http.aclose()

    def _cache_put(self, cache_key: tuple[str, str], obj_key: str) -> None:
        self._key_cache[cache_key] = obj_key
        self._key_cache.move_to_end(cache_key)
        while len(self._key_cache) > self._max_cache_size:
            self._key_cache.popitem(last=False)

    def _cache_get(self, cache_key: tuple[str, str]) -> str | None:
        obj_key = self._key_cache.get(cache_key)
        if obj_key is not None:
            self._key_cache.move_to_end(cache_key)
        return obj_key

    @property
    def _rg_segment_index(self) -> int:
        # Object key layout: [prefix segments...] / namespace / resource_group_id / artifact_id
        return len(self._prefix_segments) + 1

    def _object_key(self, namespace: str, resource_group_id: str, artifact_id: str) -> str:
        ns = _validate_path_segment(namespace, "namespace")
        rg = _validate_path_segment(resource_group_id, "resource_group_id")
        aid = _validate_path_segment(artifact_id, "artifact_id")
        parts = [*self._prefix_segments, ns, rg, aid]
        return "/".join(parts)

    def _build_base_url_and_path(self, key: str | None = None) -> tuple[str, str, str]:
        """Return ``(origin_url, sigv4_host_header, canonical_uri)``."""
        if self._endpoint_url is not None:
            parsed = urllib.parse.urlparse(self._endpoint_url)
            host = _format_sigv4_host(parsed)
            base_path = parsed.path.rstrip("/")
            raw_path = (
                f"{base_path}/{self._bucket}/{key}" if key else f"{base_path}/{self._bucket}"
            )
            normalized_path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
            canonical_uri = _encode_s3_path(normalized_path)
            return f"{parsed.scheme}://{host}", host, canonical_uri

        host = f"{self._bucket}.s3.{self._region}.amazonaws.com"
        canonical_uri = _encode_s3_path(f"/{key}" if key else "/")
        return f"https://{host}", host, canonical_uri

    def _compute_sigv4(
        self,
        *,
        method: str,
        canonical_uri: str,
        canonical_query: str,
        signed_headers_map: Mapping[str, str],
        payload_hash: str,
        ts: datetime,
    ) -> tuple[str, str, str, str]:
        """Compute ``(amz_date, credential_scope, signed_headers, signature_hex)``."""
        amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = ts.strftime("%Y%m%d")
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        sorted_headers = sorted((k.lower(), v.strip()) for k, v in signed_headers_map.items())
        canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted_headers)
        signed_headers = ";".join(k for k, _ in sorted_headers)
        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self._secret_access_key, date_stamp, self._region)
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return amz_date, credential_scope, signed_headers, signature

    def presign_url(
        self,
        *,
        method: Literal["PUT", "GET"],
        key: str,
        expires_seconds: int | None = None,
        now: datetime | None = None,
    ) -> str:
        """Generate a SigV4 query-string pre-signed URL for ``PUT`` or ``GET``."""
        ts = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = ts.strftime("%Y%m%d")
        expires = self._url_ttl_seconds if expires_seconds is None else expires_seconds

        origin, host, canonical_uri = self._build_base_url_and_path(key)
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        query_params: dict[str, str] = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self._access_key_id}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": "host",
        }
        canonical_query = _canonical_query_string(query_params)
        _, _, _, signature = self._compute_sigv4(
            method=method,
            canonical_uri=canonical_uri,
            canonical_query=canonical_query,
            signed_headers_map={"host": host},
            payload_hash="UNSIGNED-PAYLOAD",
            ts=ts,
        )
        return f"{origin}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"

    def _sign_request_headers(
        self,
        *,
        method: str,
        key: str | None,
        query_params: Mapping[str, str] | None = None,
        payload: bytes = b"",
        now: datetime | None = None,
    ) -> tuple[str, dict[str, str]]:
        ts = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        origin, host, canonical_uri = self._build_base_url_and_path(key)
        canonical_query = _canonical_query_string(query_params or {})
        payload_hash = hashlib.sha256(payload).hexdigest()
        amz_date_pre = ts.strftime("%Y%m%dT%H%M%SZ")

        amz_date, credential_scope, signed_headers, signature = self._compute_sigv4(
            method=method,
            canonical_uri=canonical_uri,
            canonical_query=canonical_query,
            signed_headers_map={
                "host": host,
                "x-amz-content-sha256": payload_hash,
                "x-amz-date": amz_date_pre,
            },
            payload_hash=payload_hash,
            ts=ts,
        )
        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self._access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        url = f"{origin}{canonical_uri}"
        if canonical_query:
            url = f"{url}?{canonical_query}"
        headers = {
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": auth_header,
        }
        return url, headers

    async def _list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        continuation_token: str | None = None
        client = self._http.get()

        while True:
            params: dict[str, str] = {"list-type": "2", "prefix": prefix}
            if continuation_token:
                params["continuation-token"] = continuation_token
            url, headers = self._sign_request_headers(
                method="GET", key=None, query_params=params
            )
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            next_token: str | None = None
            is_truncated = False
            for elem in root.iter():
                tag = elem.tag.split("}", 1)[-1]
                if tag == "Key" and elem.text:
                    keys.append(elem.text)
                elif tag == "NextContinuationToken" and elem.text:
                    next_token = elem.text
                elif tag == "IsTruncated" and elem.text:
                    is_truncated = elem.text.strip().lower() == "true"
            if not is_truncated or not next_token:
                break
            continuation_token = next_token
        return keys

    async def _delete_key(self, key: str) -> None:
        url, headers = self._sign_request_headers(method="DELETE", key=key)
        resp = await self._http.get().delete(url, headers=headers)
        if resp.status_code != 404:
            resp.raise_for_status()

    async def issue_upload_url(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        filename: str,
        mime: str,
    ) -> Mapping[str, str]:
        """Issue an ``artifact://`` URI and SigV4 pre-signed ``PUT`` URL."""
        artifact_uri = new_artifact_uri()
        artifact_id = _parse_artifact_id(artifact_uri)
        key = self._object_key(namespace, resource_group_id, artifact_id)
        self._cache_put((namespace, artifact_id), key)
        return {
            "artifact_uri": artifact_uri,
            "upload_url": self.presign_url(method="PUT", key=key),
            "method": "PUT",
            "key": key,
        }

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        """Resolve an artifact strictly inside ``namespace`` and issue a SigV4 ``GET`` URL."""
        ns = _validate_path_segment(namespace, "namespace")
        artifact_id = _parse_artifact_id(artifact_uri)
        key = self._cache_get((ns, artifact_id))
        if key is None:
            ns_prefix = f"{self._prefix}/{ns}/" if self._prefix else f"{ns}/"
            candidates = await self._list_keys(ns_prefix)
            suffix = f"/{artifact_id}"
            for candidate in candidates:
                if candidate.endswith(suffix):
                    key = candidate
                    self._cache_put((ns, artifact_id), key)
                    break
        if key is None:
            raise FileNotFoundError(f"Artifact '{artifact_id}' not found in namespace '{ns}'")
        return self.presign_url(method="GET", key=key)

    async def delete_blob(
        self,
        *,
        namespace: str,
        artifact_uri: str,
        resource_group_id: str | None = None,
    ) -> bool:
        """Delete a single S3 artifact object scoped strictly to ``namespace`` (and optional RG)."""
        ns = _validate_path_segment(namespace, "namespace")
        artifact_id = _parse_artifact_id(artifact_uri)
        rg_seg = (
            _validate_path_segment(resource_group_id, "resource_group_id")
            if resource_group_id
            else None
        )
        key = self._cache_get((ns, artifact_id))
        if key is not None and rg_seg is not None and not _matches_rg_segment(
            key, self._rg_segment_index, rg_seg
        ):
            key = None
        if key is None:
            if rg_seg is not None:
                prefix = (
                    f"{self._prefix}/{ns}/{rg_seg}/" if self._prefix else f"{ns}/{rg_seg}/"
                )
            else:
                prefix = f"{self._prefix}/{ns}/" if self._prefix else f"{ns}/"
            candidates = await self._list_keys(prefix)
            suffix = f"/{artifact_id}"
            for candidate in candidates:
                if candidate.endswith(suffix):
                    key = candidate
                    break
        if key is None:
            return False
        await self._delete_key(key)
        self._key_cache.pop((ns, artifact_id), None)
        return True

    async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
        """List and delete all objects matching ``namespace`` or ``resource_group`` via SigV4."""
        sid = _validate_path_segment(scope_id, "scope_id")
        rg_index = self._rg_segment_index

        if scope_type == "namespace":
            list_prefix = f"{self._prefix}/{sid}/" if self._prefix else f"{sid}/"
            matching_keys = await self._list_keys(list_prefix)
        elif scope_type == "resource_group":
            list_prefix = f"{self._prefix}/" if self._prefix else ""
            keys = await self._list_keys(list_prefix)
            matching_keys = [k for k in keys if _matches_rg_segment(k, rg_index, sid)]
        else:
            raise ValueError(f"Unsupported scope_type '{scope_type}'")

        for key in matching_keys:
            await self._delete_key(key)

        matching_set = set(matching_keys)
        stale_cache_keys = [
            cache_k
            for cache_k, cached_obj_key in self._key_cache.items()
            if cached_obj_key in matching_set
            or (scope_type == "namespace" and cache_k[0] == sid)
            or (
                scope_type == "resource_group"
                and _matches_rg_segment(cached_obj_key, rg_index, sid)
            )
        ]
        for cache_k in stale_cache_keys:
            self._key_cache.pop(cache_k, None)


# ---------------------------------------------------------------------------
# 4. WebhookActorCallbackSink & OtelTelemetrySink
# ---------------------------------------------------------------------------

_OTEL_METRIC_LOW_CARDINALITY_KEYS: frozenset[str] = frozenset(
    {
        "event",
        "backend_type",
        "provider",
        "model",
        "namespace",
        "machine_owner_rg_id",
        "billing_resource_group_id",
    }
)


def _resolve_otlp_signal_url(endpoint: str, signal: Literal["traces", "metrics"]) -> str:
    """Resolve an OTLP HTTP signal URL without doubling ``/v1/traces`` or ``/v1/metrics``."""
    trimmed = endpoint.rstrip("/")
    target_suffix = f"/v1/{signal}"
    if trimmed.endswith(target_suffix):
        return trimmed
    for other in ("/v1/traces", "/v1/metrics", "/v1/logs"):
        if trimmed.endswith(other):
            return trimmed.removesuffix(other) + target_suffix
    return f"{trimmed}{target_suffix}"


class WebhookActorCallbackSink(ActorCallbackSink):
    """Non-blocking HMAC-signed webhook implementation of ``ActorCallbackSink``."""

    def __init__(
        self,
        *,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        dispatcher: CallbackDispatcher | None = None,
    ) -> None:
        if dispatcher is not None:
            self._dispatcher: CallbackDispatcher | None = dispatcher
        elif webhook_url:
            self._dispatcher = CallbackDispatcher(
                webhook_url=webhook_url,
                secret=webhook_secret,
            )
        else:
            self._dispatcher = None

    @property
    def dispatcher(self) -> CallbackDispatcher | None:
        """Underlying ``CallbackDispatcher``, or ``None`` when no webhook URL is configured."""
        return self._dispatcher

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        """Enqueue callback asynchronously without blocking the caller's Thread lease."""
        if self._dispatcher is None:
            return None
        self._dispatcher.enqueue(event_type=event_type, payload=payload)
        return None

    async def close(self, *, drain_timeout: float | None = 5.0) -> None:
        """Drain and close the background callback dispatcher if configured."""
        if self._dispatcher is not None:
            await self._dispatcher.close(drain_timeout=drain_timeout)


class OtelTelemetrySink(TelemetrySink):
    """Standard OpenTelemetry OTLP HTTP + Prometheus ``TelemetrySink`` implementation.

    Reads ``OTEL_EXPORTER_OTLP_ENDPOINT`` and ``OTEL_SERVICE_NAME`` directly from
    the environment unless overridden. All attributes are scrubbed via
    ``scrub_telemetry_attributes`` before emission so secrets never enter traces
    or metrics and cross-group Machine usage attributes to ``machine_owner_rg_id``.
    OTel Counter attributes are restricted to low-cardinality keys to prevent
    unbounded metric series growth.
    """

    def __init__(
        self,
        *,
        metrics: KalyMetrics | None = None,
        otlp_endpoint: str | None = None,
        service_name: str | None = None,
        span_exporter: SpanExporter | None = None,
        metric_reader: MetricReader | None = None,
    ) -> None:
        self._metrics = metrics if metrics is not None else KalyMetrics()
        endpoint = (
            otlp_endpoint
            if otlp_endpoint is not None
            else os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        )
        svc_name = (
            service_name
            if service_name is not None
            else os.environ.get("OTEL_SERVICE_NAME", "kaly-server")
        )
        self._otlp_endpoint: str | None = endpoint.rstrip("/") if endpoint else None
        self._service_name = svc_name
        self._tracer_provider: TracerProvider | None = None
        self._meter_provider: MeterProvider | None = None
        self._usage_counter: Any = None

        resource = Resource.create({"service.name": self._service_name})

        if span_exporter is not None:
            self._tracer_provider = TracerProvider(resource=resource)
            self._tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
            self._tracer = self._tracer_provider.get_tracer("kaly.telemetry")
        elif self._otlp_endpoint:
            self._tracer_provider = TracerProvider(resource=resource)
            self._tracer_provider.add_span_processor(
                BatchSpanProcessor(
                    OTLPSpanExporter(
                        endpoint=_resolve_otlp_signal_url(self._otlp_endpoint, "traces")
                    )
                )
            )
            self._tracer = self._tracer_provider.get_tracer("kaly.telemetry")
        else:
            self._tracer = otel_trace.get_tracer("kaly.telemetry")

        resolved_reader: MetricReader | None = metric_reader
        if resolved_reader is None and self._otlp_endpoint:
            resolved_reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(
                    endpoint=_resolve_otlp_signal_url(self._otlp_endpoint, "metrics")
                )
            )
        if resolved_reader is not None:
            self._meter_provider = MeterProvider(
                resource=resource, metric_readers=[resolved_reader]
            )
            meter = self._meter_provider.get_meter("kaly.telemetry")
            self._usage_counter = meter.create_counter(
                name="kaly.usage.events",
                description="Sanitized Kaly usage telemetry events",
            )

    @property
    def metrics(self) -> KalyMetrics:
        """Prometheus ``KalyMetrics`` instance updated by this sink."""
        return self._metrics

    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        """Scrub attributes, update Prometheus metrics, and emit sanitized OTel telemetry."""
        clean = self._metrics.record_usage_metrics(metrics)
        span_attrs: dict[str, str | int | float | bool] = {}
        for key, value in clean.items():
            if isinstance(value, (str, int, float, bool)):
                span_attrs[key] = value
            elif value is not None:
                span_attrs[key] = json.dumps(value, sort_keys=True, separators=(",", ":"))

        with self._tracer.start_as_current_span("kaly.telemetry.usage") as span:
            for key, value in span_attrs.items():
                span.set_attribute(key, value)
        if self._usage_counter is not None:
            counter_attrs = {
                k: v for k, v in span_attrs.items() if k in _OTEL_METRIC_LOW_CARDINALITY_KEYS
            }
            self._usage_counter.add(1, attributes=counter_attrs)

    def shutdown(self) -> None:
        """Flush and shut down OTel trace/metric providers if configured."""
        if self._tracer_provider is not None:
            self._tracer_provider.shutdown()
        if self._meter_provider is not None:
            self._meter_provider.shutdown()


# ---------------------------------------------------------------------------
# 5. StandaloneAdapter Factory (entry point: kaly.integrations -> standalone)
# ---------------------------------------------------------------------------


def build_adapter(
    settings: StandaloneAdapterSettings | None = None,
) -> IntegrationAdapter:
    """Build Kaly's config-driven built-in integration bundle (D9).

    Selects ``HttpAdmissionProvider`` when ``KALY_ADMISSION_URL`` is set,
    otherwise ``FileAdmissionProvider``.
    """
    resolved = settings if settings is not None else StandaloneAdapterSettings()

    admission: AdmissionProvider
    if resolved.admission_url:
        token = (
            resolved.admission_token.get_secret_value()
            if resolved.admission_token is not None
            else None
        )
        admission = HttpAdmissionProvider(
            admission_url=resolved.admission_url,
            admission_token=token,
            timeout_seconds=resolved.admission_timeout_seconds,
        )
    else:
        admission = FileAdmissionProvider(
            manifest_path=resolved.profile_manifest_path or resolved.manifest_path
        )

    model_gateway = DirectModelGateway()

    artifact_store: ArtifactStore
    if resolved.artifact_backend == "s3":
        if not resolved.s3_bucket:
            raise ValueError(
                "KALY_S3_BUCKET is required when KALY_ARTIFACT_BACKEND='s3'"
            )
        access_key = (
            resolved.s3_access_key_id.get_secret_value()
            if resolved.s3_access_key_id is not None
            else ""
        )
        secret_key = (
            resolved.s3_secret_access_key.get_secret_value()
            if resolved.s3_secret_access_key is not None
            else ""
        )
        if not access_key or not secret_key:
            raise ValueError(
                "KALY_S3_ACCESS_KEY_ID and KALY_S3_SECRET_ACCESS_KEY are required "
                "when KALY_ARTIFACT_BACKEND='s3'"
            )
        artifact_store = S3ArtifactStore(
            bucket=resolved.s3_bucket,
            region=resolved.s3_region,
            access_key_id=access_key,
            secret_access_key=secret_key,
            endpoint_url=resolved.s3_endpoint_url,
            prefix=resolved.s3_prefix,
            url_ttl_seconds=resolved.artifact_url_ttl_seconds,
        )
    else:
        signing_secret = (
            resolved.artifact_signing_secret.get_secret_value()
            if resolved.artifact_signing_secret is not None
            else None
        )
        artifact_store = LocalFsArtifactStore(
            data_dir=resolved.artifact_data_dir or resolved.data_dir,
            base_url=resolved.artifact_base_url,
            signing_secret=signing_secret,
            url_ttl_seconds=resolved.artifact_url_ttl_seconds,
        )

    cb_url = resolved.callback_url or resolved.webhook_url
    cb_secret_obj = resolved.callback_secret or resolved.webhook_secret
    cb_secret = cb_secret_obj.get_secret_value() if cb_secret_obj is not None else None
    actor_callbacks = WebhookActorCallbackSink(
        webhook_url=cb_url,
        webhook_secret=cb_secret,
    )
    telemetry = OtelTelemetrySink()

    return IntegrationAdapter(
        name="standalone",
        admission=admission,
        model_gateway=model_gateway,
        artifact_store=artifact_store,
        actor_callbacks=actor_callbacks,
        telemetry=telemetry,
    )


__all__ = [
    "DirectModelGateway",
    "FileAdmissionProvider",
    "HttpAdmissionProvider",
    "LocalFsArtifactStore",
    "OtelTelemetrySink",
    "S3ArtifactStore",
    "StandaloneAdapterSettings",
    "WebhookActorCallbackSink",
    "build_adapter",
]
