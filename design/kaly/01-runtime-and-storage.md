# Kaly Runtime Design 01: Process Architecture, Multi-Replica Scheduling, and Authoritative Storage

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-4 / LD-5 / LD-7 / LD-12**)

---

## 1. Process Split and Multi-Replica Topology (LD-5)

Coupling HTTP/SSE serving and long-running Agent execution loops inside a single process causes rolling deploys to interrupt active turns and heavy workloads to starve streaming connections. Kaly (`apps/kaly/server`, Python FastAPI + SQLModel + Alembic, toolchain `uv` + `pyrefly`) runs from one image split by `MODE=gateway | worker | all`:

| Dimension | `kaly-gateway` (`MODE=gateway`) | `kaly-worker` (`MODE=worker`) |
| --- | --- | --- |
| **Role & Network Surface** | **Stateless** HTTP & SSE service (runs on an internal network behind a host backend or edge auth proxy) | **Stateful execution pool** with **zero inbound listening ports** |
| **Core Responsibilities** | 1) Validation, idempotent persistence, and queries for the HTTP Control API (`/v3/*`, including `/v3/threads/{id}/sources\|inbox\|poll\|withdraw`);<br/>2) Standard SSE observation stream `GET /v3/threads/{id}/stream` (PG `after_seq`/`Last-Event-ID` replay -> `replay_end` -> Redis Pub/Sub live fan-out for `live_event` and optional `delta`);<br/>3) Constant-time Bearer token auth;<br/>4) **Direct Machine APIs** (`create`, `fork`, `snapshots`, `exec`, `keep-awake`, `files/*`, `retire`) directly over `OpenSolMachineRuntime` (or via a direct internal HTTP/gRPC machine proxy in segmented networks — **strictly never via Redis**) | 1) Claiming and running `pydantic-ai` Thread Loops via PG `FOR UPDATE SKIP LOCKED` + `Lease/Fencing Token` over `kaly_switchboard_inbox`;<br/>2) Tool execution (`allow \| deny` binary policy), direct Worker-side MCP clients, faithful `kaly_thread_events` trajectory persistence, and `control_plane` `Checkpoint` management;<br/>3) **`OutboundCallbackWorker`**: PG `SKIP LOCKED` durable signed HTTP webhook dispatcher over `kaly_outbound_deliveries`;<br/>4) Leader-elected Lease Reaper, Generalized Worker Idle Stopper, and Stage-2/3 GC |
| **Inter-Process Communication** | **Strictly zero Redis RPC**: Thread writes persist to PG first and publish lightweight best-effort Redis nudges (`kaly:wake`, `kaly:thread:{id}:control`); live `ThreadEvent`s and read-only `delta` chunks flow back from Workers via Redis Pub/Sub (`kaly:thread:{id}:events`). **Redis is never used for synchronous request-reply RPC or binary file transfer.** | Subscribes to `kaly:thread:{id}:control` only for currently leased active Threads to receive sub-second `steer` / `cancel` / `revocation` nudges, backed by DB checks at step boundaries; subscribes to `kaly:machine:revocations` to evict pooled OpenSOL handles |
| **Machine Backend Network Access** | **Allowed to hold direct OpenSOL backend connectivity** (pooling `AsyncBackend` handles locally for synchronous Direct Machine APIs; in strict network-segmented deployments, an optional internal HTTP/gRPC Machine-Proxy service may mediate without ever routing through Redis) | Holds OpenSOL backend connectivity (`OpenSolMachineRuntime`) and outbound SPI / LLM / MCP network access, exposing zero inbound ports |
| **Lossless Rolling Deployment** | `SIGTERM` -> stop accepting new requests -> emit terminal `going_away` SSE error event and close active SSE streams so clients reconnect cleanly via `Last-Event-ID` / `after_seq` | `SIGTERM` -> stop claiming new Threads -> grace period (60–120s) for active turns to finish -> remaining active turns checkpoint at the next safe step boundary, transition to `interrupted(reason="worker_draining")`, and release their leases for immediate takeover |

---

## 2. Multi-Replica Scheduling: PG Claim Queue, Single-Writer Lease, and Crash Harvesting

### 2.1 Sticky-Free Task Claiming (PG Source of Truth + Redis Nudge)

1. When the Gateway receives any write command (`POST /v3/threads/{id}/inbox`, `poll`, `cancel`, `withdraw`, `compact`, `reset-context`, `revocation`):
   - Inside a PostgreSQL transaction, it writes `kaly_switchboard_inbox` or `kaly_control_signals` and updates `kaly_threads.(has_pending_work, wake_requested_at, next_wake_at)` (`high` / `normal` / explicit `poll` set `has_pending_work = true` and clear `next_wake_at = NULL`; `low` alone does not wake an `idle` Thread unless `poll` is called);
   - After commit, it publishes best-effort lightweight Redis notifications (`kaly:wake` for immediate wakes; `kaly:thread:{id}:control` for in-flight `high`-priority `"steer"` and control signals), keeping end-to-end wake latency under 10ms.
2. Upon receiving `kaly:wake` (backed by a 1–2s DB fallback poll so Redis jitter or restarts never lose work), an idle Worker claims up to its local concurrency slots atomically:

```sql
SELECT thread_id
FROM kaly_threads
WHERE status IN ('idle', 'interrupted')
  AND has_pending_work = true
  AND (next_wake_at IS NULL OR next_wake_at <= now())
  AND (lease_expires_at IS NULL OR lease_expires_at < now())
ORDER BY wake_requested_at ASC
FOR UPDATE SKIP LOCKED
LIMIT :batch;
```

### 2.2 Single-Writer Mutual Exclusion: Lease + Fencing Token

- Within the claim transaction, the Worker atomically sets `status = 'running'`, `lease_owner = :worker_id`, `lease_expires_at = now() + interval '30 seconds'`, and `fencing_token = fencing_token + 1`.
- A background heartbeat renews the lease every ~10s (`WHERE thread_id = :id AND fencing_token = :token`).
- **Every state write enforces fencing**: consuming `kaly_switchboard_inbox`, persisting `kaly_thread_checkpoints`, appending `kaly_thread_events`, updating `kaly_tool_effects`, and enqueueing `kaly_outbound_deliveries` all assert `fencing_token = :token`. A fenced stale Worker immediately aborts its local task.

### 2.3 Honest Liveness: Lease Reaper

A leader-elected **Lease Reaper** coroutine (using a PostgreSQL Advisory Lock) inside `kaly-worker`:
- Scans `status = 'running' AND lease_expires_at < now()`, atomically appends `worker_lease_expired(previous_owner, expired_at)` to `kaly_thread_events`, transitions the Thread to `interrupted`, clears `lease_owner`, and leaves recovery deterministic for the next claim;
- Physical `Machine` dormancy needs no Lease Reaper action: when a Worker dies, its in-memory keepalive stops and dormancy falls back to backend inactivity TTL or the Generalized Worker Idle Stopper.

---

## 3. PostgreSQL Authoritative Storage Model (LD-4 / LD-7 / LD-12)

Kaly owns a dedicated PostgreSQL logical database (`kaly`, managed exclusively via **SQLModel + Alembic** in `apps/kaly/server/migrations/`). In standard self-hosted deployments (such as Kapy), Kaly and the host application may share one PostgreSQL server instance using **strictly separate logical databases** (`kaly` vs. `kapy`) with **zero cross-database SQL JOINs** and **zero direct external DB/Redis reads**.

### 3.1 Design of the 13 Core Tables

| # | Table | Primary Key / Key Indexes | Core Columns and Responsibilities |
| --- | --- | --- | --- |
| 1 | `kaly_resource_groups` | `resource_group_id`; `(namespace, status)` | Purely flat lifecycle fate-sharing container scoped to `namespace` (default `"default"`): `status` (`active \| retired`), `metadata_json`, timestamps. **Zero parent hierarchy and zero multi-agent credit/pause columns.** |
| 2 | `kaly_machines` | `machine_id`; `(resource_group_id, status)`, `(backend_type, status, last_used_at)` | Logical `Machine` aggregate owned by a single `ResourceGroup` (**LD-7**): open `backend_type: TEXT`, immutable `ownership_mode` (`managed \| attached`), credential-free `machine_ref`, non-cascading provenance `parent_machine_id` & `base_snapshot_id`, `access_mode` (`concurrent \| exclusive_shell`), honest 4-state `status` (`active \| retired \| destroyed \| detached`), `last_used_at`, optional bounded Layer-1 `awake_until`, GC retry state, and `next_gc_at`. |
| 3 | `kaly_snapshots` | `snapshot_id`; `(namespace, resource_group_id)`, `(source_machine_id)` | Pure logical immutable `Snapshot` metadata decoupled from source `Machine` lifetime (`backend_type`, `snapshot_ref`, `actual_fidelity: memory_and_fs \| filesystem_only`, `source_machine_id`, `metadata_json`), reusable 1:N via `CreateMachineRequest.source`. |
| 4 | `kaly_thread_machines` | `(thread_id, machine_id)` PK; `(thread_id, alias)` UNIQUE; `(machine_id)` | M:N `Thread <-> Machine` mount edge within the same `namespace`: `alias`, `is_default`, `permissions` (`rw \| ro`), `mounted_at`. Cross-`namespace` mounts fail closed with `403 cross_namespace_forbidden`. |
| 5 | `kaly_threads` | `thread_id`; `(resource_group_id)`, `(namespace, profile_id)`, partial index `(wake_requested_at) WHERE has_pending_work` | Standalone `Thread` identity **with integrated Switchboard mailbox header** (**D1**): `namespace`, `resource_group_id`, optional opaque `profile_id`, `status` (`idle \| running \| interrupted \| archived`), `has_pending_work`, `wake_requested_at`, `next_wake_at`, `last_config_hash`, `lease_owner`, `lease_expires_at`, `fencing_token`, `last_seq` (for `kaly_thread_events`), `last_inbox_seq` (monotonic arrival sequence for `kaly_switchboard_inbox`), and optional non-secret `inline_runtime_config_json`. |
| 6 | `kaly_switchboard_sources` | `(thread_id, source_id)` PK (`thread_id` FK `ON DELETE CASCADE`) | Per-`Thread` `source_id` line bindings: `source_id` (e.g., `"room:r_1"`, `"dm:u_1"`, `"workflow:wf_9"`), `display_name`, `writable: bool`, `metadata_json`, timestamps. |
| 7 | `kaly_switchboard_inbox` | `inbox_id` (`inb_...`); UNIQUE `(thread_id, inbox_seq)`; partial UNIQUE `(thread_id, idempotency_key)`; partial `(thread_id, source_id, inbox_seq) WHERE status = 'pending'`; partial `(thread_id, external_message_id) WHERE status = 'pending'` | Per-`Thread` prioritized inbound queue (`thread_id` FK `ON DELETE CASCADE`): `inbox_seq`, `source_id`, `priority` (`low \| normal \| high`), `arrived_at`, `status` (`pending \| consumed \| withdrawn \| dropped`), optional `idempotency_key` & `external_message_id`, `sender_label`, `body_text`, `attachments_json`, `metadata_json`, `drop_reason`, `consumed_at`. Wire fields preserve forward compatibility for future scheduling enhancements (**D2**). |
| 8 | `kaly_control_signals` | `signal_id`; `(thread_id, status, created_at)` | Cross-process control intents (`cancel(cooperative \| force)`, `compact`, `reset_context`, `revocation_check`), persisted by Gateway + nudged via Redis, consumed by the lease-holding Worker. |
| 9 | `kaly_thread_events` | `event_id` (`evt_...`); UNIQUE `(thread_id, seq)`; `(thread_id, turn_id)` | **Faithful, lossless per-`Thread` trajectory & committed reply ledger**: `seq`, `turn_id`, `event_type` (`input_ingested`, `context_injected`, `assistant_step`, `tool_call`, `tool_result`, `reply_committed`, `turn_ended`, `cancelled`, `interrupted`, `config_changed`, `admission_denied`, `input_dropped`, `context_compacted`, `context_reset`, `worker_lease_expired`), `payload_json`, `created_at`. |
| 10 | `kaly_thread_checkpoints` | `(thread_id, checkpoint_seq)` | Disposable `control_plane`-only `pydantic-ai` working-memory cache: `state` (`complete \| interrupted \| invalidated`), `config_hash`, `last_folded_event_seq`, `last_machine_state_digest`, serialized `snapshot_payload`, timestamps. |
| 11 | `kaly_tool_effects` | `(thread_id, tool_call_id)` UNIQUE | Two-phase tool side-effect ledger (`tool_name`, `idempotency_class`, `status: started \| completed \| failed \| interrupted`), preventing blind replay of undecided side effects after crash/force-cancel. |
| 12 | `kaly_outbound_deliveries` | `delivery_id` (`dlv_...`); UNIQUE `(event_id)`; partial `ix_kaly_obd_claim` `(next_attempt_at) WHERE status IN ('pending', 'delivering')` | **Durable PG `SKIP LOCKED` Outbox** for `OutboundCallbackWorker` (**D3-B**): `namespace`, `resource_group_id`, `thread_id` (FK `ON DELETE CASCADE`), `event_id`, `event_type` (`reply_committed \| turn_ended \| cancelled \| interrupted \| archived \| admission_denied`), `payload_json`, `status` (`pending \| delivering \| delivered \| failed \| dropped`), `attempts`, `next_attempt_at` (also lease deadline while `delivering`), `lease_owner`, `last_error`, timestamps. |
| 13 | `kaly_tombstones` | `(scope_type, scope_id)` | Native-dimension (`namespace \| resource_group`) Stage-3 deletion fences preventing resurrection and driving physical GC purge. |

### 3.2 Zero Static-Credentials-at-Rest Invariant (LD-6)

All 13 PostgreSQL tables and all Redis keys **must never store** plaintext tokens, LLM API keys, MCP credentials, or webhook signing secrets. Webhook signing secrets (`KALY_CALLBACK_SECRET`) and Admission tokens (`KALY_ADMISSION_TOKEN`) live strictly in process memory.

---

## 4. Three-Stage Lifecycle and Worker-Side Physical GC (LD-12)

| Stage | Trigger Entry | `Thread` & `Switchboard` Changes | `Machine` Changes | `kaly_thread_events` |
| --- | --- | --- | --- | --- |
| **Stage 1: Turn Idle** | Natural turn completion / waiting on external callback | `Thread` `running -> idle`; lease released at zero compute cost | Turn-scoped in-memory `MachineLease` released; logical `status` stays `active`; physical sleep follows backend TTL or Idle Stopper | Full read/write |
| **Stage 2: Business Retirement (`retire` / `archive`)** | `POST /v3/resource-groups/{id}/retire` (or local `threads/{id}/archive` / `machines/{id}/retire`) | Group `retire` synchronously force-cancels and transitions owned `Thread`s to `archived`, drops unconsumed `kaly_switchboard_inbox` items, emits terminal `archived` callback, and notifies live SSE streams (`event: error`, `code: retired`). Single-thread `archive` affects only that `Thread`. | Owned `managed` `Machine`s transition `retired -> destroyed` via Worker GC; owned `attached` `Machine`s transition synchronously to `detached` without touching external hosts; all mounts pointing to owned machines are forcefully detached; external cross-group borrowed `Machine`s are **only unmounted, never destroyed or detached**. | **Read-only retained** (full trajectory remains inspectable & replayable) |
| **Stage 3: Physical Purge (`tombstones` / Retention)** | `POST /v3/tombstones` (`namespace \| resource_group`) or retention expiry | Writes fence to block resurrection; physically purges `kaly_threads`, `kaly_switchboard_*`, `kaly_control_signals`, `kaly_thread_checkpoints`, `kaly_tool_effects`, `kaly_outbound_deliveries`, and `kaly_thread_events` | Force-destroys remaining `managed` `Machine`s, detaches remaining `attached` bindings, deletes `kaly_snapshots`, and calls `ArtifactStore.purge_scope(...)` | **Physically deleted** |

### 4.1 Worker Background Loops (Leader-Elected / Pool-Wide)

1. **Retired `managed` Machine destruction (`retired -> destroyed`)**: Scans `kaly_machines(ownership_mode='managed', status='retired')` and tombstone matches, idempotently calls `destroy_machine(machine_ref)`, and transitions to `destroyed` once confirmed (retrying failures with exponential backoff via `next_gc_at`).
2. **Generalized Worker Idle Stopper**: For every `managed` backend projecting `sleep_behavior = 'ephemeral'` (`SandboxCapabilities.stop.preserves_memory == false`, e.g. `docker`, `openshell`, `agent-sandbox`), scans `status = 'active' AND ownership_mode = 'managed' AND last_used_at < now() - idle_stop_ttl AND (awake_until IS NULL OR awake_until < now())` and calls `sandbox.stop()` while leaving logical `status = 'active'`.
3. **Cold Checkpoint Pruning & Stage-3 Tombstone Purge**: Prunes aged `kaly_thread_checkpoints` past retention while retaining `kaly_thread_events` (cold wake re-initializes cleanly via lightweight summary seed); physically purges tombstoned scopes across PostgreSQL and `ArtifactStore`.
