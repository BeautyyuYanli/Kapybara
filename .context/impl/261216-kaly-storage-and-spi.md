# Implementation Delivery: Kaly Storage Layer, Initial Migration, and SPI (`kaly-storage-and-spi`)

## 1. Interfaces and Contracts

### Process Configuration (`kaly.config`)
- `KalySettings` (`env_prefix="KALY_"`, `extra="ignore"`) retains all existing process fields (`mode`, `host`, `port`, `database_url`, `redis_url`, `api_token`, `integration`) and adds core storage/scheduling knobs: `db_pool_size` (10), `db_max_overflow` (20), `db_pool_timeout` (30.0), `db_echo` (False), and `lease_ttl_seconds` (30).
- Standalone adapter settings live separately in `StandaloneAdapterSettings` (`kaly.spi.standalone`), keeping `KalySettings` and external adapters decoupled.

### Storage Engine, Redis, IDs, Errors, and Repositories (`kaly.storage`)
- **Database lifecycle**: `Database(settings)` and `Database.from_url(url, ...)` construct the async `psycopg` SQLAlchemy engine and `async_sessionmaker[AsyncSession]` eagerly (without reading unrelated `KALY_*` env vars in `from_url`). Exposes `session()`, `ping()`, `dispose()`, and module helpers `init_db(settings)` / `dispose_db(db)`.
- **Redis client**: `RedisClient(redis_url)` wraps `redis.asyncio.Redis` with canonical keys (`WAKE_CHANNEL = "kaly:wake"`, `channel_stream_key`, `thread_events_key`, `thread_control_key`), JSON publish/subscribe helpers, `ping()`, and `close()`.
- **Identifiers**: `uuid7()`, `new_id(prefix)`, and `new_artifact_uri()` (`artifact://<uuidv7>`) generate monotonic RFC 9562 UUIDv7 strings (delegating to Python 3.14 `uuid.uuid7` with a monotonic fallback for Python 3.12–3.13).
- **Domain errors**: 6-class hierarchy rooted at `StorageError(message, *, code=None, details=None)` (`NotFoundError`, `ForbiddenError`, `ConflictError`, `TombstonedError(ConflictError)`, `FencingError(ConflictError)`), serializing via `to_dict()` with stable machine-readable wire codes (`not_found`, `forbidden`, `conflict`, `tombstoned`, `fencing_token_mismatch`, `target_archived`, `channel_retired`, `immutable_field`, `invalid_state`, `duplicate`).
- **Repositories (`kaly.storage.repositories`)**: Transactional async functions accepting `AsyncSession` covering ResourceGroups (including atomic `credit_pool_group_id` credit deduction/reset and `auto_wake_paused` circuit breaker), Machines (including GC and Idle Stopper queries and `keep_awake`), Thread-Machine mounts, Channels and explicit ChannelMembers, ChannelMessages (monotonic `seq` allocation, `idempotency_key` dedup, atomic cross-channel mirror writes, fail-closed PostgreSQL FTS requiring explicit `message_kinds` and scope), Threads (implicit RG/Channel creation, `FOR UPDATE SKIP LOCKED` claiming, fenced lease renewal/release, expired-lease reaping), InboxDeliveries, ControlSignals, ThreadEvents, ThreadCheckpoints, ToolEffects, PendingActions, and Tombstones.

### Outbound SPI Contracts, Shared Plumbing, and `StandaloneAdapter` (`kaly.spi`)
- **Protocols & compatibility (`kaly.spi.protocols`, `kaly.spi.loader`)**:
  - Preserves all 5 core `Protocol` interfaces (`AdmissionProvider`, `ModelGateway`, `ArtifactStore`, `ActorCallbackSink`, `TelemetrySink`), `IntegrationAdapter`, and zero-arg `load_integration(spec)` so external plugins (such as `kapy_integration`) remain structurally and runtime compatible.
  - Extends `AdmissionRequest` with optional `inline_runtime_config: Mapping[str, Any] | None = None`.
  - Adds `AdmissionError`, `AdmissionDeniedError(status_code, reason, details)` (permanent 401/403/404), and `AdmissionTransientError(status_code, reason, retry_after_seconds)` (transient 5xx/429/timeout).
  - Adds `ModelStreamChunk` (`text_delta | thinking_delta | tool_call_delta | usage | done`) and `StreamingModelGateway(ModelGateway, Protocol)` defining `stream(...)`.
  - Adds a single `/host/*` reverse-H2 extension hook via `IntegrationAdapter.host_asgi_app: Any | None = None` and `register_host_asgi(adapter, app)`.
- **Shared SPI plumbing (`kaly.spi.plumbing`)**:
  - `AdmissionGuard` + `compute_backoff_seconds`: normalizes permanent denial vs. transient backoff, tracks renewal windows (`is_renewal_due`), and keeps `ephemeral_credentials` strictly in Worker memory (evicting cached credentials on denial).
  - `sanitize_history_for_provider_switch`: strips vendor-private opaque metadata (`provider_details`, thinking/thought signatures, encrypted reasoning blocks, `cache_control`) on provider-family switches while preserving tool-call arguments, tool-return payloads, and untyped `tool_calls` schemas verbatim.
  - `CallbackDispatcher` + `sign_webhook_payload` / `verify_webhook_signature`: non-blocking bounded async outbox delivering signed webhooks (`X-Kaly-Event-Id`, `X-Kaly-Timestamp`, `X-Kaly-Signature: v1=<HMAC-SHA256(secret, f"{ts}.{raw_body}")>`) with bounded exponential backoff on network/`429`/`5xx` and immediate stop on non-retryable responses.
  - `KalyMetrics`, `is_sensitive_key`, `scrub_telemetry_attributes`, `render_prometheus_metrics`: registers the 5 standard Prometheus metrics (`kaly_pending_work_queue_depth`, `kaly_worker_active_leases`, `kaly_ws_active_subscriptions`, `kaly_machine_idle_stops_total`, `kaly_machine_lost_total`), normalizes `machine_owner_rg_id` billing attribution, and scrubs credential keys without redacting LLM token usage counters or limits.
- **Built-in `StandaloneAdapter` (`kaly.spi.standalone`)**:
  - `FileAdmissionProvider`: loads YAML/JSON manifests with `mtime_ns`-based hot reload and inline `runtime_config` overlay, resolves `env://` and `file://` secrets strictly into `ephemeral_credentials` in memory, rejects literal or nested plaintext secrets (HTTP 403), and computes deterministic `sha256:` `config_hash` over secret-free `runtime_config`.
  - `DirectModelGateway`: async `invoke()` and `stream()` over `httpx` for `openai`/`openai_compatible`, `anthropic`, and `gemini`/`google`, plus `build_pydantic_ai_model(provider_config, credentials)` binding ephemeral in-memory credentials without mutating `os.environ`.
  - `LocalFsArtifactStore`: stores immutable blobs and sidecar metadata under `<data_dir>/artifacts/<namespace>/<resource_group_id>/<artifact_id>`, issues/verifies short-lived HMAC-SHA256 tokens (`sign_blob_token`, `verify_blob_token`, `write_blob`, `read_blob`) for `/v3/artifacts/blob/{token}`, enforces namespace/path-segment isolation, and atomically purges scopes via rename-and-delete.
  - `S3ArtifactStore`: pure-Python AWS SigV4 pre-signed `PUT`/`GET` URLs and signed `ListObjectsV2`/`DELETE` scope purges (supporting virtual-hosted AWS S3, custom endpoints/ports, and arbitrary multi-segment `s3_prefix`), with a bounded LRU lookup cache invalidated on purge.
  - `WebhookActorCallbackSink` & `OtelTelemetrySink`: asynchronous signed webhook emission via `CallbackDispatcher` and Prometheus + OTLP HTTP telemetry export (using `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME`) with scrubbed spans and low-cardinality metric attributes.

---

## 2. Underlying Data Models and Storage

- **14 Core PostgreSQL Tables (`kaly.storage.models` & Alembic `0001_initial_kaly_schema`)**:
  `kaly_resource_groups`, `kaly_machines`, `kaly_channels`, `kaly_threads`, `kaly_thread_machines`, `kaly_channel_members`, `kaly_channel_messages`, `kaly_inbox_deliveries`, `kaly_control_signals`, `kaly_thread_events`, `kaly_thread_checkpoints`, `kaly_tool_effects`, `kaly_pending_actions`, and `kaly_tombstones`.
- **Database-enforced invariants**:
  - Zero plaintext credentials stored in any table or Redis payload (LD-6).
  - Flat `ResourceGroup` ownership (no parent-child RG hierarchy) and homogeneous `Channel` bus (no `kind`, `owner_thread_id`, or `human_chat_enabled`).
  - Partial unique index `uq_kaly_tm_one_exec_host_per_thread` + CHECK `ck_kaly_tm_exec_host_rw` enforcing at most one `rw` `is_execution_host` per Thread.
  - Partial index `ix_kaly_threads_pending_wake` on `(wake_requested_at) WHERE has_pending_work` and `ix_kaly_threads_running_lease` on `(lease_expires_at) WHERE status = 'running'`.
  - Partial unique index `uq_kaly_pending_actions_active_dedup` on `(thread_id, tool_name, args_hash) WHERE status = 'pending'`.
  - CHECK `ck_kaly_chk_locality_host` enforcing `host_machine_id IS NULL` for `control_plane` checkpoints.
  - Generated stored `TSVECTOR` (`search_vector`) + GIN index `ix_kaly_channel_messages_fts` on `kaly_channel_messages.body_text`.
  - `kaly_tombstones` strictly constrained to `scope_type IN ('namespace', 'resource_group')`.

---

## 3. Lifecycles

- **Thread Claim, Fencing & Expiration**: `claim_pending_threads` atomically claims eligible `idle`/`interrupted` Threads via `FOR UPDATE SKIP LOCKED`, increments `fencing_token`, and sets `status='running'`, `lease_owner`, and `lease_expires_at`. Every fenced worker write (`renew_lease`, `release_lease`, `append_thread_event`, `save_checkpoint`, `upsert_tool_effect`, optional fenced `append_channel_message`) validates `fencing_token` in SQL and raises `FencingError` on mismatch. `reap_expired_leases` transitions expired `running` Threads to `interrupted`, clears lease ownership, and records `worker_lease_expired`.
- **Three-Stage Ownership & Retirement**:
  - **Stage 2 (`retire_resource_group` / `archive_channel` / `archive_thread` / `retire_machine`)**: Archiving running Threads increments `fencing_token`, clears lease and pending-work fields, transitions `status` to `'archived'`, and emits `cancel(mode='force')` signals; `release_lease` requires `status='running'`, preventing stale workers from resurrecting archived Threads. Retiring a `ResourceGroup` archives owned Channels/Threads (preserving read-only history), retires owned Machines, force-detaches mounts on owned Machines, invalidates affected `machine_local` Checkpoints, and only detaches (never retires) cross-group borrowed Machines. `archive_thread(..., archive_channel_if_last=True)` locks `Channel -> Thread` consistently to prevent lock-order deadlocks.
  - **Stage 3 (`create_tombstone` / `purge_tombstoned_scope`)**: Tombstones block writes with `TombstonedError`; physical purge removes all scoped entities (including cross-channel `kaly_channel_members` entries for purged Threads), invalidates external `machine_local` checkpoints referencing purged Machines, and records `purged_at`.
- **Client & Artifact Cleanup**: `Database.dispose()`, `RedisClient.close()`, `CallbackDispatcher.close()`, `DirectModelGateway.close()`, and `S3ArtifactStore.close()` release pooled connections cleanly on shutdown. `LocalFsArtifactStore` and `S3ArtifactStore` implement `purge_scope(scope_type, scope_id)` for Stage 3 blob reclamation.

---

## 4. Other Externally Observable Behavior

- `apps/kaly/server/pyproject.toml` declares `"sqlalchemy[asyncio]>=2.0"` alongside `pydantic-ai-slim[anthropic,google,mcp,openai]>=2.54.0`, `pyyaml>=6.0`, `prometheus-client>=0.21`, `zstandard>=0.23`, and `opentelemetry-{api,sdk,exporter-otlp-proto-http}>=1.29` so async SQLAlchemy imports (`greenlet`) and OTLP HTTP export work out of the box without `boto3`/`botocore`.
- If `KALY_ARTIFACT_SIGNING_SECRET` is omitted in standalone `LocalFsArtifactStore`, an ephemeral per-process CSPRNG key is generated in memory; multi-process (`gateway` + `worker`) deployments or restarts requiring stable signed blob URLs must configure an explicit signing secret.
- PostgreSQL integration tests require `KALY_TEST_DATABASE_URL` explicitly (never falling back to runtime `KALY_DATABASE_URL`), preventing accidental truncation of development databases.
