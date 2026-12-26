# Kaly Runtime Design 07: Built-In Config-Driven Adapters, Optional SPI Loader, and Shared Plumbing

Back to Kaly Overview: [README.md](./README.md) · Interfaces: [05-interfaces.md](./05-interfaces.md) §3 · OpenSOL Machine Runtime: [06-opensol-machine-runtime.md](./06-opensol-machine-runtime.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-3 / LD-4 / LD-6 / LD-9 / LD-12**)

> **Design Principle (D9)**: External hosts should be able to integrate with Kaly **through startup configuration alone — zero custom Python packages required**. Kaly ships production-ready, config-driven built-in adapters for all 5 outbound roles (`HttpAdmissionProvider`, `FileAdmissionProvider`, `WebhookActorCallbackSink`, `DirectModelGateway`, `S3ArtifactStore` / `LocalFsArtifactStore`, and `OtelTelemetrySink`), while keeping the Python entry-point SPI (`KALY_INTEGRATION`) strictly as an optional advanced extension mechanism for deep platform integrations.

---

## 1. Shared Runtime Plumbing Built Into Kaly Core

Every deployment (config-driven default or custom Python SPI) shares the same five host-agnostic runtime subsystems:

| Subsystem | Shared Responsibility in Kaly Core | Extension Boundary |
| --- | --- | --- |
| **Admission Lifecycle & Backoff Guard** | Invokes `AdmissionProvider` on every wake and proactively before credential TTL expiry (~15m, `purpose: wake \| renew`); enforces permanent denial (`401/403/404` -> `admission_denied` + mark inbox `dropped`) vs. transient backoff (`5xx` -> `next_wake_at`); keeps ephemeral credentials strictly in Worker process memory | Built-in `HttpAdmissionProvider` / `FileAdmissionProvider` or custom Python `AdmissionProvider` |
| **Cross-Provider History Sanitizer** | Strips vendor-private opaque fields (`provider_details`, thinking signatures, encrypted reasoning blocks) whenever a turn-boundary config change switches LLM provider families (**LD-9**) | `ModelGateway` executes upstream streaming inference |
| **Artifact Bus & OpenSOL Transfer Bridge** | Exposes `upload_artifact` / `download_artifact` native tools, enforces size/SHA-256 verification, and streams between `ArtifactStore` and OpenSOL Layer-2 `Connection.transfer` (`file` / `archive`) | Built-in `S3ArtifactStore` / `LocalFsArtifactStore` or custom `ArtifactStore` |
| **Durable Outbox Callback Dispatcher** | `OutboundCallbackWorker` (`kaly-worker`) claims `kaly_outbound_deliveries` via PG `SKIP LOCKED` + zero-delay Redis nudge, decoupling slow external endpoints from the `Thread` lease and guaranteeing at-least-once delivery of `reply_committed` and lifecycle events | Built-in `WebhookActorCallbackSink` or custom `ActorCallbackSink` |
| **Standard OTel & Prometheus Instrumentation** | Emits consistent OTel spans (`thread.turn`, `admission.check`, `model.invoke`, `tool.call`, `mcp.call`, `machine.acquire`, `machine.exec`, `reply.commit`) with secret scrubbing, plus Prometheus `/metrics` (`kaly_pending_work_queue_depth`, `kaly_worker_active_leases`, `kaly_sse_active_streams`, `kaly_machine_idle_stops_total`, `kaly_machine_lost_total`) | Built-in `OtelTelemetrySink` or custom `TelemetrySink` |

---

## 2. Built-In Config-Driven Adapters (Zero Custom Host Package Required)

### 2.1 `HttpAdmissionProvider` & `FileAdmissionProvider` (`AdmissionProvider`)

Kaly selects the default `AdmissionProvider` automatically from configuration:

1. **`HttpAdmissionProvider` (default for external host apps such as Kapy)**:
   - Enabled when `KALY_ADMISSION_URL` is configured (paired with optional `KALY_ADMISSION_TOKEN`, sent via `Authorization: Bearer` or `X-Kaly-Admission-Token`, and `KALY_ADMISSION_TIMEOUT_SECONDS = 10.0`).
   - Sends `POST <KALY_ADMISSION_URL>` with JSON body `{namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose, inline_runtime_config?}`:
     - `200`: parses `{config_hash, runtime_config, ephemeral_credentials, expires_at_epoch?}`;
     - `401 / 403 / 404`: raises `AdmissionDeniedError` (permanent denial — stops retries, marks pending inbox `dropped`);
     - `429 / 5xx` / timeout / network error: raises `AdmissionTransientError` (bounded exponential backoff via `next_wake_at`, honoring `Retry-After`).
2. **`FileAdmissionProvider` (standalone / CI / static manifests)**:
   - Used when `KALY_ADMISSION_URL` is unset. Reads YAML/JSON manifests (`profiles`, `providers`, `machine_profiles`, `mcp_servers`) keyed by `profile_id`, plus optional non-secret inline `runtime_config` passed on `POST /v3/threads`.
   - Enforces secret hygiene (**LD-6**): references secrets exclusively via `env://VAR_NAME` or `file:///run/secrets/...` resolved into memory at wake time.

### 2.2 `WebhookActorCallbackSink` (`ActorCallbackSink`)

- Enabled when `KALY_CALLBACK_URL` is configured (optional `KALY_CALLBACK_SECRET` for HMAC-SHA256 signing and `KALY_CALLBACK_ALLOWED_HOSTS` for SSRF allowlisting).
- Driven by `OutboundCallbackWorker` over `kaly_outbound_deliveries` ([03-switchboard-and-streaming.md](./03-switchboard-and-streaming.md) §3):
  - Delivers `reply_committed`, `turn_ended`, `cancelled`, `interrupted`, `archived`, and `admission_denied` events;
  - Headers: `X-Kaly-Event-Id` (idempotency key), `X-Kaly-Delivery-Id`, `X-Kaly-Timestamp`, `X-Kaly-Signature: v1=<HMAC-SHA256(secret, f"{ts}.{raw_body}")>`;
  - Retries `429` / `5xx` / transport errors up to 6 attempts with exponential backoff; halts immediately on other `4xx`.

### 2.3 `DirectModelGateway` (`ModelGateway`)

- Uses `pydantic-ai-slim` native streaming adapters (`OpenAI`, `Anthropic`, `Google Gemini`, generic `OpenAI-Compatible` including LiteLLM / OpenRouter / vLLM, Bedrock, Vertex) parameterized strictly by ephemeral in-memory credentials from `AdmissionProvider`.

### 2.4 `S3ArtifactStore` & `LocalFsArtifactStore` (`ArtifactStore`)

Both expose immutable `artifact://<uuidv7>` URIs (selected via `KALY_ARTIFACT_BACKEND=local_fs | s3`):
- **`S3ArtifactStore`** (distributed production: AWS S3 / MinIO / R2): issues short-lived pre-signed `PUT` / `GET` URLs and deletes matching `(namespace, resource_group_id)` prefixes on `purge_scope`.
- **`LocalFsArtifactStore`** (single-node / dev): stores immutable blobs under `<data_dir>/artifacts/<namespace>/<resource_group_id>/<artifact_id>`, issues short-lived HMAC-signed URLs served via Gateway `/v3/artifacts/blob/{token}`, and removes matching directories atomically on `purge_scope`.

### 2.5 `OtelTelemetrySink` (`TelemetrySink`)

- Exports standard OTLP traces/metrics (`OTEL_EXPORTER_OTLP_ENDPOINT`, graceful no-op when unset) plus Prometheus `/metrics`.

---

## 3. Optional Python Entry-Point SPI (`KALY_INTEGRATION`)

For deep custom platforms (such as Dify integrating its internal hosted-model billing proxy and managed file service):
- Setting `KALY_INTEGRATION=<name>` (entry point group `kaly.integrations`) or `KALY_INTEGRATION=<module.path:factory>` loads a custom `IntegrationAdapter(name, admission, model_gateway, artifact_store, actor_callbacks, telemetry)` implementing the 5 structural `Protocol`s in `kaly.spi.protocols`.
- Default `KALY_INTEGRATION=builtin` (or `standalone`) assembles the config-driven adapters in §2 directly — zero external integration packages needed.
