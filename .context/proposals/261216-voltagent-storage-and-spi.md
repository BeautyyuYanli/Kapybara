# Proposal: VoltAgent Storage Layer, Initial Migration, and SPI (`voltagent-storage-and-spi`)

## 1. Scope and File Ownership

This proposal specifies Wave 1 / Node N1 (`voltagent-storage-and-spi`) inside `apps/voltagent/server`, establishing the PostgreSQL/Redis persistence foundation and Outbound SPI runtime contracts for Wave 2/3 modules (`egress`, `gateway`, `machine`, `loop`, `worker`).

Owned files:

- `apps/voltagent/server/pyproject.toml`
- `apps/voltagent/server/alembic.ini`
- `apps/voltagent/server/migrations/**`
- `apps/voltagent/server/src/voltagent/config.py`
- `apps/voltagent/server/src/voltagent/storage/**`
- `apps/voltagent/server/src/voltagent/spi/**`
- `apps/voltagent/server/tests/conftest.py`, `test_storage_*.py`, `test_spi_*.py`

Existing integration packages (`packages/kapy_integration`) import `voltagent.spi` protocols, `IntegrationAdapter`, and zero-arg `load_integration`; all existing method signatures and dataclass fields remain backwards-compatible.

---

## 2. Dependencies and Configuration

### 2.1 `apps/voltagent/server/pyproject.toml`

Add production dependencies keeping the dependency set minimal and `uv`-resolvable on Python 3.12–3.14:

- `pydantic-ai-slim[anthropic,google,mcp,openai]>=2.54.0` (adds `anthropic` extra alongside existing `google,mcp,openai`)
- `pyyaml>=6.0` (YAML manifest loading in `FileAdmissionProvider`)
- `prometheus-client>=0.21` (Prometheus metrics registry)
- `zstandard>=0.23` (portable `tar.zst` archive dependency shared with downstream Wave 2/3 nodes)
- `opentelemetry-api>=1.29`, `opentelemetry-sdk>=1.29`, `opentelemetry-exporter-otlp-proto-http>=1.29` (OTLP HTTP export)

S3 SigV4 pre-signed URLs and object deletion use a lightweight pure-Python SigV4 signer over `httpx` instead of `boto3`/`botocore`.

### 2.2 Configuration Boundary (`config.py` vs. `StandaloneAdapterSettings`)

- **`apps/voltagent/server/src/voltagent/config.py` (`VoltAgentSettings`)**:
  Preserves all existing process fields (`mode`, `host`, `port`, `database_url`, `redis_url`, `api_token`, `integration`) and adds only core storage/scheduling knobs:
  - `db_pool_size: int = 10`, `db_max_overflow: int = 20`, `db_pool_timeout: float = 30.0`, `db_echo: bool = False`
  - `lease_ttl_seconds: int = 30`
- **`voltagent/spi/standalone.py` (`StandaloneAdapterSettings`)**:
  Encapsulates standalone-adapter-only settings (`env_prefix="VOLTAGENT_"`, `extra="ignore"`), mirroring `KapyIntegrationSettings` so core `VoltAgentSettings` stays adapter-agnostic:
  - Admission: `manifest_path: str | None = None`
  - ArtifactStore: `artifact_backend: Literal["local", "s3"] = "local"`, `data_dir: str = ".voltagent-data"`, `artifact_base_url: str = "http://127.0.0.1:8000"`, `artifact_signing_secret: SecretStr | None = None`, `artifact_url_ttl_seconds: int = 600`
  - S3 (when `artifact_backend == "s3"`): `s3_bucket: str | None = None`, `s3_region: str = "us-east-1"`, `s3_endpoint_url: str | None = None`, `s3_access_key_id: SecretStr | None = None`, `s3_secret_access_key: SecretStr | None = None`, `s3_prefix: str = "artifacts"`
  - Webhook: `webhook_url: str | None = None`, `webhook_secret: SecretStr | None = None`
  - OTel reads standard `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME` environment variables directly.

No plaintext provider or sandbox credentials are ever written to PostgreSQL or Redis.

---

## 3. PostgreSQL & Redis Storage Layer (`voltagent.storage`)

### 3.1 Package Layout

- `voltagent/storage/ids.py`: RFC 9562 UUIDv7-based sortable string ID generator (`new_id(prefix)` and `new_artifact_uri() -> "artifact://<uuidv7>"`).
- `voltagent/storage/errors.py`: Compact 6-class domain error hierarchy:
  - `StorageError(code, message, details=...)`
  - `NotFoundError(StorageError)`
  - `ForbiddenError(StorageError)`
  - `ConflictError(StorageError)` (covers structured wire codes such as `target_archived`, `channel_retired`, `immutable_field`, `invalid_state`, `duplicate`)
  - `TombstonedError(ConflictError)`
  - `FencingError(ConflictError)`
- `voltagent/storage/models.py`: All 14 SQLModel tables, `target_metadata = SQLModel.metadata`, and domain `Literal` / constant sets.
- `voltagent/storage/db.py`: `Database` initialized eagerly in `__init__` with `create_async_engine` (`postgresql+psycopg://` async pool configurable via `VoltAgentSettings`) and `async_sessionmaker[AsyncSession]`, exposing `session()`, `ping()`, and `dispose()`, plus module lifecycle helpers `init_db(settings) -> Database` and `dispose_db(db) -> None`.
- `voltagent/storage/redis.py`: `RedisClient` async wrapper (`redis.asyncio.Redis`) exposing key helpers (`WAKE_CHANNEL = "voltagent:wake"`, `channel_stream_key`, `thread_events_key`, `thread_control_key`), JSON pub/sub publish & subscribe helpers, `ping()`, and `close()`.
- `voltagent/storage/repositories.py`: Transactional async repository functions taking `AsyncSession` for Wave 2/3 services.

### 3.2 Data Model (14 Core `voltagent_*` Tables)

All timestamps use `TIMESTAMPTZ` (UTC). All JSON columns use PostgreSQL `JSONB`. Zero tables store plaintext API keys, tokens, or signing secrets.

1. **`voltagent_resource_groups`**:
   - PK: `resource_group_id: str`
   - Columns: `namespace: str = "default"`, `status: str = "active"` (`active | retired`), `auto_wake_credit_limit: int | None`, `auto_wake_credits: int | None`, `credit_pool_group_id: str` (defaults to own `resource_group_id`), `auto_wake_paused: bool = False`, `created_at`, `updated_at`, `retired_at: datetime | None`.
   - Flat ownership: no `parent_resource_group_id`.
   - Indexes: `(namespace, status)`.
   - Checks: valid `status`, non-negative credit values when non-null.

2. **`voltagent_machines`**:
   - PK: `machine_id: str`
   - Columns: `namespace: str = "default"`, `resource_group_id: str` (FK `voltagent_resource_groups`), `backend_type: str` (open text), `machine_ref: str`, `base_snapshot_id: str | None`, `access_mode: str = "concurrent"` (`concurrent | exclusive_shell`), `allow_cross_group_mount: bool = False`, `status: str = "active"` (`active | retired | destroyed`), `last_used_at`, `awake_until: datetime | None`, `gc_attempts: int = 0`, `gc_last_error: str | None`, `next_gc_at: datetime | None`, `created_at`, `updated_at`, `retired_at`, `destroyed_at`.
   - Indexes: `(resource_group_id, status)`, `(backend_type, status, last_used_at)`, `(namespace, status)`, partial index `(next_gc_at) WHERE status = 'retired'`.

3. **`voltagent_channels`**:
   - PK: `channel_id: str`
   - Columns: `namespace: str = "default"`, `resource_group_id: str` (FK `voltagent_resource_groups`), `status: str = "active"` (`active | archived`), `dispatch_policy: str = "mention_only"` (`mention_only | moderator | broadcast`), `default_responder: str | None`, `last_seq: int = 0`, `created_at`, `updated_at`, `archived_at`.
   - Homogeneous bus: no `kind`, `owner_thread_id`, or `human_chat_enabled`.
   - Indexes: `(resource_group_id, status)`, `(namespace, status)`.

4. **`voltagent_threads`**:
   - PK: `thread_id: str`
   - Columns: `namespace: str = "default"`, `profile_id: str | None`, `resource_group_id: str` (FK `voltagent_resource_groups`), `channel_id: str` (FK `voltagent_channels`, NOT NULL, immutable), `last_consumed_channel_seq: int = 0`, `status: str = "idle"` (`idle | running | interrupted | archived`), `has_pending_work: bool = False`, `wake_requested_at: datetime | None`, `next_wake_at: datetime | None`, `addressing_mode: str = "strict_addressed"` (`strict_addressed | implicit_default_recipient`), `last_config_hash: str | None`, `harness_config: dict | None` (JSONB), `inline_runtime_config: dict | None` (JSONB, non-secret standalone config), `lease_owner: str | None`, `lease_expires_at: datetime | None`, `fencing_token: int = 0`, `last_seq: int = 0`, `created_at`, `updated_at`, `archived_at`.
   - Indexes: `(resource_group_id)`, `(channel_id)`, `(namespace, profile_id)`, partial index `(wake_requested_at) WHERE has_pending_work`, partial index `(lease_expires_at) WHERE status = 'running'`.

5. **`voltagent_thread_machines`**:
   - Composite PK: `(thread_id, machine_id)` (FKs with `ON DELETE CASCADE`)
   - Columns: `alias: str`, `is_default: bool = False`, `is_execution_host: bool = False`, `permissions: str = "rw"` (`rw | ro`), `mounted_at`.
   - Constraints & Indexes: `UNIQUE (thread_id, alias)`, `CHECK (NOT is_execution_host OR permissions = 'rw')`, partial unique index `(thread_id) WHERE is_execution_host`, index `(machine_id)`.

6. **`voltagent_channel_members`**:
   - Composite PK: `(channel_id, actor_kind, actor_id)` (FK `voltagent_channels` `ON DELETE CASCADE`)
   - Columns: `role: str` (`member | moderator | direct | chat_user | observer | external_sender`), `created_at`, `updated_at`.
   - Index: `(actor_kind, actor_id)`.

7. **`voltagent_channel_messages`**:
   - PK: `message_id: str`
   - Columns: `channel_id: str` (FK `voltagent_channels` `ON DELETE CASCADE`), `seq: int`, `idempotency_key: str | None`, `message_kind: str` (`chat | action_card | actor_signal | system`), `from_kind: str`, `from_id: str`, `from_display_name: str | None`, `to_kind: str`, `to_id: str`, `origin: str = "user"` (`user | notification | automation`), `causation_id: str | None`, `correlation_id: str | None`, `target_message_id: str | None`, `body_text: str = ""`, `attachments_json: list` (JSONB), `metadata_json: dict` (JSONB), `search_vector` (`TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', coalesce(body_text, ''))) STORED`), `created_at`.
   - Constraints & Indexes: `UNIQUE (channel_id, seq)`, `UNIQUE (idempotency_key)`, GIN index on `search_vector`, `(channel_id, message_kind, seq)`.

8. **`voltagent_inbox_deliveries`**:
   - PK: `delivery_id: str`
   - Columns: `target_thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `channel_message_id: str | None` (FK `voltagent_channel_messages` `ON DELETE CASCADE`), `action_id: str | None`, `delivery_kind: str = "message"` (`message | execute_approved_action | action_denied`), `input_id: str | None`, `when: str = "now"` (`now | after_turn | when_idle | interrupt`), `priority: int = 0`, `status: str = "pending"` (`pending | consumed | withdrawn | dropped`), `drop_reason: str | None`, `created_at`, `consumed_at`.
   - Indexes: `(target_thread_id, status, priority, created_at)`, `(target_thread_id, input_id)`.

9. **`voltagent_control_signals`**:
   - PK: `signal_id: str`
   - Columns: `thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `kind: str` (`cancel | compact | revocation_check | rebuild_context`), `status: str = "pending"` (`pending | consumed | expired`), `payload_json: dict` (JSONB), `created_at`, `consumed_at`.
   - Index: `(thread_id, status, created_at)`.

10. **`voltagent_thread_events`**:
    - PK: `event_id: str`
    - Columns: `thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `seq: int`, `turn_id: str | None`, `causation_message_id: str | None`, `event_type: str`, `payload_json: dict` (JSONB), `created_at`.
    - Constraints & Indexes: `UNIQUE (thread_id, seq)`, `(thread_id, turn_id)`.

11. **`voltagent_thread_checkpoints`**:
    - PK: `checkpoint_id: str`
    - Columns: `thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `checkpoint_seq: int`, `locality: str = "control_plane"` (`control_plane | machine_local`), `harness_type: str = "pydantic_ai"` (`pydantic_ai | oar`), `state: str = "complete"` (`complete | interrupted | invalidated`), `config_hash: str | None`, `last_consumed_channel_seq: int = 0`, `snapshot_payload: dict | None` (JSONB), `oar_runtime: str | None`, `harness_session_id: str | None`, `host_machine_id: str | None` (FK `voltagent_machines` `ON DELETE SET NULL`), `session_dir: str | None`, `invalidated_reason: str | None`, `created_at`, `updated_at`.
    - Constraints & Indexes: `UNIQUE (thread_id, checkpoint_seq)`, `CHECK ((locality = 'control_plane' AND host_machine_id IS NULL) OR locality = 'machine_local')`, `(host_machine_id)`.

12. **`voltagent_tool_effects`**:
    - PK: `effect_id: str`
    - Columns: `thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `tool_call_id: str`, `turn_id: str | None`, `tool_name: str`, `idempotency_class: str = "non_idempotent"` (`idempotent | non_idempotent | read_only`), `status: str = "started"` (`started | completed | failed | interrupted`), `result_summary: dict | None` (JSONB), `created_at`, `updated_at`.
    - Constraints & Indexes: `UNIQUE (thread_id, tool_call_id)`, `(thread_id, status)`.

13. **`voltagent_pending_actions`**:
    - PK: `action_id: str`
    - Columns: `thread_id: str` (FK `voltagent_threads` `ON DELETE CASCADE`), `turn_id: str | None`, `tool_call_id: str | None`, `tool_name: str`, `args_hash: str`, `validated_args: dict` (JSONB), `override_args: dict | None` (JSONB), `answered_by: str | None`, `status: str = "pending"` (`pending | approved | denied | cancelled | executed | rejected_by_config_change`), `channel_message_id: str | None`, `created_at`, `updated_at`, `resolved_at`.
    - Indexes: `(thread_id, tool_name, args_hash, status)`, partial unique index `(thread_id, tool_name, args_hash) WHERE status = 'pending'`.

14. **`voltagent_tombstones`**:
    - Composite PK: `(scope_type, scope_id)`
    - Columns: `scope_type: str` (`namespace | resource_group`), `scope_id: str`, `reason: str | None`, `created_at`, `purged_at`.

### 3.3 Alembic Initial Migration

Create `apps/voltagent/server/migrations/versions/0001_initial_voltagent_schema.py` defining all 14 tables, CHECK constraints, unique constraints, partial indexes (`ix_voltagent_threads_pending_wake`, `uq_voltagent_tm_one_exec_host_per_thread`, `uq_voltagent_pending_actions_active_dedup`, `ix_voltagent_machines_retired_gc`, `ix_voltagent_threads_running_lease`), and the PostgreSQL `TSVECTOR` generated column + GIN index, with a symmetric `downgrade()` dropping tables in reverse dependency order. Update `migrations/env.py` so `voltagent.storage.models` is imported before reading `target_metadata`.

### 3.4 Repository Contracts for Wave 2/3

Provide focused, transactional async repository helpers in `voltagent/storage/repositories.py`:

- **Fencing enforcement**: Worker state writes (`append_thread_event`, `save_checkpoint`, `upsert_tool_effect`, `renew_lease`, `release_lease`) validate `voltagent_threads.fencing_token == expected_token` in SQL and raise `FencingError` on mismatch. `release_lease` accepts optional post-turn fields (`status`, `last_consumed_channel_seq`, `last_config_hash`, `has_pending_work`, `next_wake_at`) to atomically update thread state and release the lease in one statement.
- **Claiming & Liveness**: `claim_pending_threads` executes `SELECT ... FOR UPDATE SKIP LOCKED` on `status IN ('idle', 'interrupted') AND has_pending_work = true AND (next_wake_at IS NULL OR next_wake_at <= now()) AND (lease_expires_at IS NULL OR lease_expires_at < now())`, atomically incrementing `fencing_token` and setting lease fields; `reap_expired_leases` transitions expired `running` threads to `interrupted`, clears `lease_owner`, and appends `worker_lease_expired`.
- **Single-owner & cross-group invariants**:
  - `create_thread` enforces `thread.resource_group_id == channel.resource_group_id`, creates implicit RG/Channel when omitted, and registers explicit `voltagent_channel_members` role (`member | moderator | direct`) in the same transaction.
  - `mount_machine` enforces same-RG by default, allowing cross-group mount only when `machine.allow_cross_group_mount == True` and `thread.namespace == machine.namespace` (else `ForbiddenError`), and enforces `is_execution_host => permissions == 'rw'`.
  - `retire_resource_group` synchronously transitions the RG to `retired`, owned channels/threads to `archived`, owned machines to `retired`, force-detaches mounts on owned machines, detaches borrowed mounts for owned threads without modifying external machines, and inserts `cancel(mode="force", reason="retired")` signals for running threads.
  - `retire_machine` transitions a single machine to `retired`, force-detaches all mounts, and invalidates any `machine_local` checkpoints referencing `host_machine_id`.
- **Anti-loop credits**: `decrement_auto_wake_credit` atomically decrements `credit_pool_group_id` when `auto_wake_credit_limit IS NOT NULL`, checking `auto_wake_paused = false` and `auto_wake_credits > 0`; `reset_auto_wake_credits` restores credits to `auto_wake_credit_limit`.
- **Messaging & Search**: `append_channel_message` locks the channel row to allocate monotonic `seq`, handles `idempotency_key` deduplication, optionally writes a zero-local-wake cross-channel mirror in the same transaction, and rejects writes to archived/tombstoned channels; `search_channel_messages` requires non-empty `message_kinds` and scopes results to authorized `resource_group_ids`/`channel_ids` using PostgreSQL FTS.
- **Tombstones**: `create_tombstone` (idempotent) + `assert_not_tombstoned` + `purge_tombstoned_scope` (Stage 3 physical deletion of records for `resource_group` or `namespace`).

---

## 4. SPI Contracts, Shared Plumbing, and `StandaloneAdapter` (`voltagent.spi`)

### 4.1 `voltagent/spi/protocols.py` and `loader.py`

- Preserve all 5 `Protocol` definitions (`AdmissionProvider`, `ModelGateway`, `ArtifactStore`, `ActorCallbackSink`, `TelemetrySink`) and `IntegrationAdapter` without breaking existing consumers (`kapy_integration`).
- Add to `AdmissionRequest`: optional `inline_runtime_config: Mapping[str, Any] | None = None` (default `None`) for standalone inline thread configs.
- Add error types: `AdmissionError`, `AdmissionDeniedError(status_code, reason)` (permanent 401/403/404), `AdmissionTransientError(status_code, reason, retry_after_seconds)` (transient 5xx/timeout).
- Add `ModelStreamChunk` and `StreamingModelGateway(ModelGateway, Protocol)` defining `stream(*, provider_config, credentials, payload) -> AsyncIterator[ModelStreamChunk]`.
- Add a single canonical `/host/*` reverse-H2 hook: `host_asgi_app: Any | None = None` on `IntegrationAdapter` plus `register_host_asgi(adapter, app) -> IntegrationAdapter` (using `dataclasses.replace`), avoiding duplicate state on `ActorCallbackSink`.
- Keep `load_integration(spec: str) -> IntegrationAdapter` strictly zero-arg (no callable-signature inspection); `standalone.build_adapter(settings: StandaloneAdapterSettings | None = None)` reads `StandaloneAdapterSettings()` from env when invoked with no arguments.

### 4.2 Shared SPI Plumbing (`voltagent/spi/plumbing.py`)

Host-agnostic subsystems shared by all adapters:

1. **`AdmissionGuard`**:
   - Invokes `AdmissionProvider.admit(request)`, classifying permanent denial (`AdmissionDeniedError`, 401/403/404) vs transient failure (`AdmissionTransientError` + bounded exponential backoff via `compute_backoff_seconds`), checking renewal window (`is_renewal_due`), and keeping `ephemeral_credentials` strictly in memory.
2. **Cross-Provider History Sanitizer (`sanitize_history_for_provider_switch`)**:
   - When switching LLM provider families (`previous_provider != next_provider`), returns a sanitized deep copy of message history stripping vendor-private opaque fields (`provider_details`, `thought_signature`, `thinking_signature`, `signature`, `encrypted_content`, `encrypted_reasoning`, `reasoning_opaque`, `cache_control`) and filtering encrypted-only reasoning parts while preserving text, tool calls, tool returns, and turn ordering.
3. **Signed Webhook Callback Dispatcher (`CallbackDispatcher`, `sign_webhook_payload`, `verify_webhook_signature`)**:
   - Computes `X-VoltAgent-Event-Id`, `X-VoltAgent-Timestamp`, and `X-VoltAgent-Signature: v1=<HMAC-SHA256(secret, f"{ts}.{raw_body}")>`.
   - Runs an async background outbox queue so `enqueue()` never blocks Thread lease release, delivering with `connect=5s, read=15s`, bounded exponential backoff retries (up to 6 attempts) on network errors / `429` / `5xx`, and immediate stop on other `4xx`.
4. **Standard OTel & Prometheus Metrics (`VoltAgentMetrics`, `scrub_telemetry_attributes`, `render_prometheus_metrics`)**:
   - Registers the 5 standard metrics on a configurable `CollectorRegistry`:
     - `voltagent_pending_work_queue_depth`
     - `voltagent_worker_active_leases`
     - `voltagent_ws_active_subscriptions`
     - `voltagent_machine_idle_stops_total`
     - `voltagent_machine_lost_total`
   - Provides secret-scrubbing attribute sanitizer and `machine_owner_rg_id` attribution normalization.

### 4.3 Concrete Built-in `StandaloneAdapter` (`voltagent/spi/standalone.py`)

1. **`FileAdmissionProvider`**:
   - Reads YAML/JSON manifests (`profiles`, `providers`, `machine_profiles`, `mcp_servers`) from `manifest_path`, hot-reloading when file `mtime_ns` changes; also supports inline `runtime_config` from `AdmissionRequest`.
   - Enforces LD-6 secret hygiene: resolves `env://VAR_NAME` and `file:///path` indirections into `ephemeral_credentials` in memory only, rejects literal plaintext secrets in secret/credential fields, and excludes all credential material from `runtime_config`.
   - Computes deterministic `config_hash = "sha256:<canonical-json-digest>"`.
   - Raises `AdmissionDeniedError` on unknown `profile_id` (404) or missing required secret / rejected literal secret (403).

2. **`DirectModelGateway`**:
   - Implements `ModelGateway.invoke(...)` and `StreamingModelGateway.stream(...)` over `httpx.AsyncClient` using ephemeral in-memory `credentials`, collapsing `openai` and `openai_compatible` into a single `base_url`-parameterized OpenAI-wire handler alongside focused `anthropic` and `gemini` (`google`) handlers, plus a `build_pydantic_ai_model(provider_config, credentials)` helper for Worker-hosted `pydantic-ai` loops.
   - Normalizes non-streaming responses (`content`, `tool_calls`, `usage`, `finish_reason`, `raw`) and SSE streaming into minimal `ModelStreamChunk` items (`text_delta`, `thinking_delta`, `tool_call_delta`, `usage`, `done`).

3. **`LocalFsArtifactStore` & `S3ArtifactStore`**:
   - Both issue `artifact://<uuidv7>` URIs.
   - `LocalFsArtifactStore`:
     - Stores immutable blobs and optional co-located `<artifact_id>.meta.json` directly under `<data_dir>/artifacts/<namespace>/<resource_group_id>/` (no separate out-of-band index), enforcing strict path-segment and namespace isolation.
     - Issues and verifies HMAC-SHA256 signed short-lived blob tokens (`sign_blob_token` / `verify_blob_token`) for `/v3/artifacts/blob/{token}`, plus `write_blob` / `read_blob` helpers.
     - Atomically removes matching `<namespace>` or `*/<resource_group_id>` trees via rename-and-delete on `purge_scope(scope_type, scope_id)`.
   - `S3ArtifactStore`:
     - Pure-Python AWS SigV4 pre-signed `PUT`/`GET` URLs (`AWS4-HMAC-SHA256`, supporting custom endpoint URLs for MinIO/R2/GCS S3-interop and configurable TTL).
     - Implements `purge_scope(scope_type, scope_id)` via SigV4-signed `ListObjectsV2` + `DeleteObject` calls over `httpx.AsyncClient`.

4. **`WebhookActorCallbackSink` & `OtelTelemetrySink`**:
   - `WebhookActorCallbackSink`: dispatches signed webhook events asynchronously through `CallbackDispatcher` when `webhook_url` is configured (no-op otherwise).
   - `OtelTelemetrySink`: records usage into `VoltAgentMetrics` and emits sanitized OTel spans/metrics via OTLP HTTP exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured.

5. **`build_adapter(settings: StandaloneAdapterSettings | None = None, *, host_asgi_app: Any | None = None) -> IntegrationAdapter`**:
   - Constructs the concrete `StandaloneAdapter` from `StandaloneAdapterSettings`, selecting `LocalFsArtifactStore` or `S3ArtifactStore` based on `settings.artifact_backend`.
