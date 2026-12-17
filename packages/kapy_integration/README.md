# `packages/kapy_integration` — Kapy Outbound SPI Package for Kaly

Independent Python package (`kapy-integration`) implementing Kaly's 5 Outbound SPI `Protocol`s for Kapy ([design/kaly_kapy_integration/README.md](../../design/kaly_kapy_integration/README.md)).

## Architecture & Isolation Boundaries

- **Dynamic startup loading**: Loaded by `apps/kaly/server` at startup via `KALY_INTEGRATION=kapy` using Python entry point group `kaly.integrations`.
- **Strict import boundary**: Modules under `src/kapy_integration/` import only from `kaly.spi` / `kaly.spi.*`, Python stdlib, and declared runtime dependencies (`httpx`, `pydantic`, `pydantic-settings`). They never import `kapy.*`, `kaly.storage.*`, non-SPI `kaly.*` modules, or `opentelemetry.*`.
- **Network-only Kapy boundary**: All communication with `apps/kapy/backend` occurs strictly over HTTP (`POST /internal/kaly/wake-admission` and `POST /internal/kaly/actor-callbacks`) authenticated with `X-Kapy-Internal-Token`. Neither Kaly nor Kapy databases are accessed directly.

## Entry Point & Exports

Registered in `pyproject.toml`:

```toml
[project.entry-points."kaly.integrations"]
kapy = "kapy_integration.adapter:build_adapter"
```

Top-level exports in `kapy_integration`:

- `build_adapter(settings=None, *, host_asgi_app=None) -> KapyIntegrationAdapter`
- `KapyIntegrationAdapter` (frozen `IntegrationAdapter` subclass compatible with `kaly.spi.register_host_asgi`; `async def aclose()` cleans up every SPI component even on partial failure, re-raising a single error directly or aggregating multiple errors in an `ExceptionGroup`)
- `KapyIntegrationSettings`
- `KapyAdmissionProvider`, `KapyModelGateway`, `KapyArtifactStore`, `KapyActorCallbackSink`, `KapyTelemetrySink`

All three loader specs resolve identically:
- `load_integration("kapy")`
- `load_integration("kapy_integration.adapter:build_adapter")`
- `load_integration("kapy_integration:build_adapter")`

`build_adapter()` succeeds with default environment variables (even when `KAPY_INTEGRATION_INTERNAL_TOKEN` is unset); fail-closed internal token checks run on Kapy internal HTTP calls.

## Environment Variables (`KAPY_INTEGRATION_*`)

When multiple variables target the same setting, the primary variable takes precedence over aliases in the order listed below; explicit keyword arguments passed to `KapyIntegrationSettings(...)` override environment variables.

| Primary Environment Variable | Alias(es) | Default | Notes |
| --- | --- | --- | --- |
| `KAPY_INTEGRATION_BASE_URL` | `KAPY_INTEGRATION_BACKEND_URL`, `KAPY_INTEGRATION_KAPY_BASE_URL` | `http://127.0.0.1:8001` | Kapy backend base URL (whitespace and trailing slashes stripped). |
| `KAPY_INTEGRATION_INTERNAL_TOKEN` | — | `None` | Shared secret sent in `X-Kapy-Internal-Token`; required (fail-closed) when calling `/internal/kaly/*`. |
| `KAPY_INTEGRATION_HTTP_TIMEOUT_SECONDS` | `KAPY_INTEGRATION_TIMEOUT_SECONDS` | `15.0` | Read/write timeout (`> 0`) for `/internal/kaly/*` control-plane HTTP calls only (connect/pool timeout is `min(5.0, http_timeout_seconds)`). Does not apply to `KapyModelGateway` (`120.0s` default) or `S3ArtifactStore` (`30.0s` default). |
| `KAPY_INTEGRATION_ADMISSION_RETRY_ATTEMPTS` | — | `3` | Total attempts (`1..10`) for retryable wake-admission failures (`408`/`429`/`5xx`/transport). |
| `KAPY_INTEGRATION_CALLBACK_RETRY_ATTEMPTS` | — | `3` | Total attempts (`1..10`) for retryable actor-callback failures (`429`/`5xx`/transport). |
| `KAPY_INTEGRATION_ARTIFACT_BACKEND` | `KAPY_INTEGRATION_ARTIFACT_MODE` | `local_fs` | `"local_fs"` (normalizes `"local"`) or `"s3"`. |
| `KAPY_INTEGRATION_ARTIFACT_DATA_DIR` | — | `.kaly-data` | Root directory for `LocalFsArtifactStore`. |
| `KAPY_INTEGRATION_ARTIFACT_BASE_URL` | — | `http://127.0.0.1:8000` | Base URL for HMAC-signed local blob URLs. |
| `KAPY_INTEGRATION_ARTIFACT_SIGNING_SECRET` | — | `None` | Optional HMAC signing secret for `LocalFsArtifactStore`. When unset, `LocalFsArtifactStore` generates an ephemeral per-process random secret (signed URLs will not survive restarts or verify across processes). |
| `KAPY_INTEGRATION_ARTIFACT_URL_TTL_SECONDS` | — | `600` | Pre-signed / HMAC URL TTL (`1..86400`). |
| `KAPY_INTEGRATION_S3_BUCKET` | — | `None` | Required when `artifact_backend == "s3"`. |
| `KAPY_INTEGRATION_S3_REGION` | — | `us-east-1` | S3 SigV4 signing region. |
| `KAPY_INTEGRATION_S3_ENDPOINT_URL` | — | `None` | Optional custom S3-compatible endpoint (MinIO / R2 / etc.). |
| `KAPY_INTEGRATION_S3_ACCESS_KEY_ID` | — | `None` | Required when `artifact_backend == "s3"`. |
| `KAPY_INTEGRATION_S3_SECRET_ACCESS_KEY` | — | `None` | Required when `artifact_backend == "s3"`. |
| `KAPY_INTEGRATION_S3_PREFIX` | — | `artifacts` | Object key prefix inside the S3 bucket. |
| `KAPY_INTEGRATION_OTEL_ENDPOINT` | — | `None` | Forwarded to `OtelTelemetrySink` (falls back to `OTEL_EXPORTER_OTLP_ENDPOINT`). |
| `KAPY_INTEGRATION_OTEL_SERVICE_NAME` | — | `None` | Forwarded to `OtelTelemetrySink` (falls back to `OTEL_SERVICE_NAME`). |

## SPI Implementations

| Kaly SPI `Protocol` | Implementation | Behavior |
| --- | --- | --- |
| `AdmissionProvider` | `KapyAdmissionProvider` (`admission.py`) | Calls `POST {kapy_base_url}/internal/kaly/wake-admission` with `X-Kapy-Internal-Token`. Pre-flight fails closed on missing token (`AdmissionTransientError(401)`) or missing `profile_id` (`AdmissionDeniedError(404)`). Normalizes Kapy's `provider.kind` -> `provider.type`, non-empty string `harness` -> `harness_type`, and three-part orthogonal `machine_profile` (`id` -> `profile_id` alongside `backend`, `ownership_mode`, `opensol_config`, `default_sandbox_spec`, optional `opensol_connection_config` / `opensol_process_manager_config`, and `daemon_dial`) at the SPI boundary while preserving original keys and `config_hash` verbatim. Classifies `401` as immediate `AdmissionTransientError` (no tight loop), `403`/`404`/`422`/permanent `4xx` as immediate `AdmissionDeniedError`, `408`/`429`/`5xx`/transport errors with bounded exponential backoff honoring numeric `Retry-After`, and malformed `200` payloads or unexpected non-200 `1xx`/`2xx`/`3xx` statuses as `502` `AdmissionTransientError`. Scrubs secrets from logs, `repr`, and error details. |
| `ModelGateway` / `StreamingModelGateway` | `KapyModelGateway` (`model_gateway.py`) | Normalizes Kapy's `provider.kind`, `ephemeral_credentials.provider_kind`, and `base_url` for Kaly's `DirectModelGateway`. `invoke()` and `stream()` share a single `ManagedAsyncClient` pool (`120.0s` default timeout) and merge per-call `extra_headers` concurrency-safely without mutating the shared client or overwriting provider auth/content-type headers. `build_pydantic_ai_model()` delegates directly to `DirectModelGateway.build_pydantic_ai_model()` with normalized `type`/`base_url` (it does not share the gateway's `ManagedAsyncClient` pool or inject `extra_headers`). |
| `ArtifactStore` | `KapyArtifactStore` (`artifact_store.py`) | Composes Kaly's `LocalFsArtifactStore` (`local_fs`) or `S3ArtifactStore` (`s3`). Validates required `KAPY_INTEGRATION_S3_*` settings eagerly (`ValueError` on omission) and forwards optional `client` only to `S3ArtifactStore` (closed via `aclose()` only when internally owned). Exposes read-only `local_fs_store` (returning the underlying `LocalFsArtifactStore` under `local_fs`, or `None` under `s3` so Kaly runtime assembly can unwrap it while keeping `KapyArtifactStore` intact for lifecycle cleanup) plus local blob helpers (`root_dir`, `sign_blob_token`, `verify_blob_token`, `write_blob`, `read_blob`) guarded with `RuntimeError` under `s3`. |
| `ActorCallbackSink` | `KapyActorCallbackSink` (`callbacks.py`) | Calls `POST {kapy_base_url}/internal/kaly/actor-callbacks` with `X-Kapy-Internal-Token`. Fails closed (`ValueError`) before network I/O when `internal_token` is unset. Preserves caller-supplied `event_id`/`idempotency_key` (or generates stable `cbk_<hex>` IDs reused across retries). After pre-flight validation, HTTP/transport failures are non-raising (retries `429`/`5xx`/transport honoring numeric `Retry-After`, logs errors when exhausted, stops immediately with a warning on non-retryable `4xx`), and omits tokens/payload values from logs and `repr`. |
| `TelemetrySink` | `KapyTelemetrySink` (`telemetry.py`) | Composes `OtelTelemetrySink` without importing `opentelemetry.*` directly. Delegates `record_usage()` directly to `OtelTelemetrySink`, which enforces `scrub_telemetry_attributes` (redacting credentials while preserving LLM token counters and normalizing `machine_owner_rg_id`), and exposes `.metrics`, idempotent `shutdown()`, and `aclose()`. |

## Verification

```bash
uv sync --package kapy-integration
uv run --no-sync --package kapy-integration ruff check packages/kapy_integration
uv run --no-sync --package kapy-integration pyrefly check packages/kapy_integration/src packages/kapy_integration/tests
uv run --no-sync --package kapy-integration pytest packages/kapy_integration/tests -v
uv run --no-sync --package kapy-integration pytest apps/kaly/server/tests/test_spi_standalone.py -k test_kapy_integration_structural_and_runtime_compatibility -v
```
