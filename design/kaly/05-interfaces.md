# Kaly Runtime Design 05: Standalone Product Boundary and Interface Contracts (HTTP / SSE / Outbound Adapters)

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Adapters & Shared Plumbing: [07-adapters-and-shared-plumbing.md](./07-adapters-and-shared-plumbing.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-2 / LD-3 / LD-5 / LD-6 / LD-7 / LD-11 / LD-12**)

> **Boundary Scope**: Complete external contract of **Kaly** as an independent foundational Agent runtime (API **`v3`**): **§1 Four Inbound HTTP Control API Groups (`/v3/*`)**, **§2 Standard SSE Observation Stream (`GET /v3/threads/{id}/stream`)**, **§3 Built-In Config-Driven Outbound Integration & Optional Python SPIs**, and **§4 Agent Runtime Tool Surface**.

---

## 1. Inbound HTTP Control API (Host -> `kaly-gateway`)

All `/v3/*` endpoints are served by `kaly-gateway` and protected strictly by `Authorization: Bearer <KALY_API_TOKEN>` in HTTP headers (fail-closed when configured).

### 1.1 `ResourceGroup` API (Flat Lifecycle Container)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/resource-groups` | Creates a flat logical `ResourceGroup` (`namespace: str = "default"`, optional `metadata`). |
| `GET /v3/resource-groups/{group_id}` | Reads status (`active \| retired`), `namespace`, `metadata`, and timestamps. |
| `GET /v3/resource-groups/{group_id}/threads` | Lists all `Thread`s owned by `group_id` with status, bound Switchboard `sources`, and mounted `machines`. |
| `GET /v3/resource-groups/{group_id}/machines` | Lists all `Machine`s owned by `group_id` with `ownership_mode`, logical `status`, and mounted `thread_id` lists. |
| `POST /v3/resource-groups/{group_id}/retire` | **Stage-2 idempotent retirement**: marks group `retired`, force-cancels and archives owned `Thread`s (dropping pending inbox items, emitting terminal callbacks & SSE `retired` errors, **retaining read-only `kaly_thread_events`**), marks owned `managed` `Machine`s `retired -> destroyed` via GC, synchronously detaches owned `attached` `Machine`s, and unmounts borrowed cross-group `Machine`s without harming external owners. |

### 1.2 `Machine` & `Snapshot` API (Direct Tier-1 OpenSOL Operations — Zero Redis RPC)

Executed directly by `kaly-gateway` over `OpenSolMachineRuntime` (or via an optional internal HTTP/gRPC machine proxy in segmented networks — **never via Redis**):

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/resource-groups/{group_id}/machines` | Creates 1 logical `Machine` (`backend_type: str` open OpenSOL string, `ownership_mode: managed \| attached = "managed"`, unified `source: null \| {"kind": "machine", "machine_id", "fidelity"} \| {"kind": "snapshot", "snapshot_id"}`, `access_mode: concurrent \| exclusive_shell`, optional `keep_awake_seconds`). |
| `GET /v3/machines/{machine_id}` | Reads logical `Machine` details (`ownership_mode`, `status: active \| retired \| destroyed \| detached`, `parent_machine_id`, `base_snapshot_id`, `access_mode`, `last_used_at`, `awake_until`, static `capabilities` with `opensol_raw`). Exposes no live physical power-state query. |
| `POST /v3/machines/{machine_id}/fork` | Live `Fork` (`Machine -> Machine`): optional `fidelity: auto \| memory_and_fs \| filesystem_only`, optional same-`namespace` `target_resource_group_id`, optional `keep_awake_seconds`; returns new `Machine` + honest `actual_fidelity` (`400 unsupported` fail-closed). |
| `POST /v3/machines/{machine_id}/snapshots`<br/>`DELETE /v3/snapshots/{snapshot_id}` | Creates or deletes a pure logical immutable `Snapshot` (reusable 1:N via `CreateMachineRequest.source`), accepting `fidelity: auto \| memory_and_fs \| filesystem_only` and returning `snapshot_id` + `actual_fidelity`. |
| `POST /v3/machines/{machine_id}/exec` | Executes a command via OpenSOL Layer-2 `Connection` (`max_output_bytes`, optional `keep_awake_seconds`; transparently wakes sleeping `managed` instances and refreshes `last_used_at`). |
| `POST /v3/machines/{machine_id}/keep-awake` | Bounded Layer-1 physical keep-awake (`duration_seconds`, capped by `max_keep_awake_seconds`; `0` cancels; unsupported/`attached` backends return `{"supported": false}`). |
| `POST /v3/machines/{machine_id}/files/{read,write,upload,download}` | Capability-gated sandbox file transfer via OpenSOL Layer-2 `Connection.transfer` (`400 unsupported` if backend lacks transfer support; large/cross-Machine files use `ArtifactStore` pre-signed URLs). |
| `POST /v3/machines/{machine_id}/retire` | Idempotently retires (`managed -> retired -> destroyed`) or detaches (`attached -> detached`) a single `Machine`, force-detaching all mounts pointing to it without affecting peer `Machine`s or `Thread`s. |

### 1.3 `Thread` & Integrated `Switchboard` API (D1 / D2)

All Switchboard operations are unified directly under `/v3/threads/{thread_id}/*` (zero separate `/v3/switchboard/endpoints/*` routes):

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/threads` | Creates a standalone `Thread` inside an existing active `ResourceGroup` (`resource_group_id`, optional opaque `profile_id`, optional non-secret inline `runtime_config`, optional initial `sources: [{source_id, display_name?, writable?, metadata?}]`, optional initial `machine_mounts: [{machine_id, alias, is_default?, permissions?}]`). |
| `GET /v3/threads/{thread_id}` | Reads `Thread` state (`idle \| running \| interrupted \| archived`), `resource_group_id`, `profile_id`, `last_seq`, `last_inbox_seq`, `last_config_hash`, bound Switchboard `sources`, and mounted `machines`. |
| `GET /v3/threads/{thread_id}/events?after_seq=0&limit=100&event_types=...&turn_id=...` | Pages through faithful durable `kaly_thread_events` trajectory & committed replies by monotonic `seq`. |
| `GET /v3/threads/{thread_id}/stream?after_seq=0&include_deltas=true` | **Standard SSE (`text/event-stream`)** real-time observation stream (see §2). |
| `GET /v3/threads/{thread_id}/sources`<br/>`POST /v3/threads/{thread_id}/sources`<br/>`DELETE /v3/threads/{thread_id}/sources?source_id=...` | Lists, idempotently binds/updates (`{source_id, display_name?, writable=true, metadata?}`), or unbinds a Switchboard `source_id` line on the `Thread`. |
| `POST /v3/threads/{thread_id}/inbox` | **Switchboard inbound enqueue (locked protocol boundary, D2)**: accepts `{source_id, priority: "low" \| "normal" \| "high" = "normal", content, sender?, idempotency_key?, external_message_id?, metadata?}` (auto-binding `source_id` as writable if unbound), returning `{inbox_id, thread_id, inbox_seq, source_id, priority, arrived_at, status}`. |
| `POST /v3/threads/{thread_id}/poll` | Explicitly wakes an `idle` `Thread` to drain pending `low`-priority Switchboard inbox items (`{woken: bool, pending_low_count: int}`). |
| `POST /v3/threads/{thread_id}/withdraw` | Marks matching unconsumed `pending` inbox items (`{"inbox_id": str}` or `{"external_message_id": str}` / `{"message_id": str}`) as `withdrawn`. |
| `POST /v3/threads/{thread_id}/machines`<br/>`DELETE /v3/threads/{thread_id}/machines/{machine_id}` | Mounts (`alias`, `is_default`, `permissions: rw \| ro`; same-`namespace` enforced fail-closed) or unmounts a `Machine` (detaches only; never destroys the `Machine`). |
| `POST /v3/threads/{thread_id}/cancel` | Persists `kaly_control_signals` + Redis nudge: `mode: "cooperative" \| "force"` and optional `reason`. |
| `POST /v3/threads/{thread_id}/compact` | Manually triggers `TieredCompaction` on the `Thread`'s `Checkpoint`. |
| `POST /v3/threads/{thread_id}/reset-context` | Discards the current `Checkpoint` and re-initializes a fresh lightweight summary-seeded baseline within the same `thread_id` (**D7**). |
| `POST /v3/threads/{thread_id}/archive` | Permanently archives the `Thread`, drops pending inbox items, detaches its `Machine` mounts (optional `retire_exclusive_machines: bool = false`), and emits terminal `archived` callback. |

### 1.4 Governance & Operations API

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/revocations` | Idempotently receives host-resolved `resource_group_ids` / `thread_ids` to abort/re-verify active Workers, evict pooled OpenSOL handles, and terminate matching live SSE streams with `code="revoked"`. |
| `POST /v3/tombstones` | **Stage-3 physical purge fence** (`scope_type: "namespace" \| "resource_group"`, `scope_id`), blocking resurrection and driving Worker GC purge across PostgreSQL, `managed` Machines, and `ArtifactStore`. |
| `GET /v3/backends` | Lists statically discovered OpenSOL backends (`opensol.list_backends()`) for host profile configuration UIs. |
| `GET /healthz` / `GET /readyz` | Gateway liveness and dependency readiness probes (PostgreSQL / Redis). |

---

## 2. Standard SSE Observation Stream (`GET /v3/threads/{thread_id}/stream`, LD-1 / D4)

Kaly exposes real-time observation strictly as standard HTTP **Server-Sent Events (`text/event-stream`)**:

- **Request**: `GET /v3/threads/{thread_id}/stream?after_seq=0&include_deltas=true`
  - Auth: `Authorization: Bearer <KALY_API_TOKEN>` header only (never query strings; `401` on failure).
  - Resume cursor: uses `Last-Event-ID` HTTP header when present, else `after_seq` query param (default `0`).
  - Pre-stream errors: `404 not_found` if thread does not exist or is tombstoned; `410 cursor_expired` if `after_seq` is older than retention.
- **SSE Event Wire Format**:
  ```text
  id: 43
  event: replay_event
  data: {"event_id":"evt_...","thread_id":"th_...","seq":43,"turn_id":"trn_...","event_type":"tool_call","payload":{...},"created_at":"..."}

  event: replay_end
  data: {"thread_id":"th_...","last_seq":48}

  event: delta
  data: {"thread_id":"th_...","turn_id":"trn_2","step":1,"kind":"thinking","text":"Checking config..."}

  event: delta
  data: {"thread_id":"th_...","turn_id":"trn_2","step":1,"kind":"text","text":"I found the issue in..."}

  id: 49
  event: live_event
  data: {"event_id":"evt_...","thread_id":"th_...","seq":49,"turn_id":"trn_2","event_type":"reply_committed","payload":{"source_id":"room:r_1","method":"direct_text","text":"...","attachments":[]},"created_at":"..."}

  : keepalive

  event: error
  data: {"code":"retired | revoked | slow_consumer | going_away","message":"..."}
  ```
- **Invariants**:
  - Only durable `replay_event` and `live_event` frames carry `id: <seq>`, ensuring native `Last-Event-ID` reconnection never loses or duplicates durable events;
  - `delta` frames carry `(turn_id, step, kind: "thinking" | "text", text)`, carry no `id:`, are omitted when `include_deltas=false`, and are **never retracted** on tool calls.

---

## 3. Outbound Integration: Config-Driven Built-In Defaults + Optional Python SPI (D9 / LD-6)

By default, external hosts integrate with Kaly **zero custom Python packages required** via startup configuration:

| Outbound Capability | Default Config-Driven Built-In Adapter | Optional Python SPI Override (`KALY_INTEGRATION`) |
| --- | --- | --- |
| **`AdmissionProvider`** | **`HttpAdmissionProvider`** (`KALY_ADMISSION_URL` + `KALY_ADMISSION_TOKEN`, `POST` returning `{config_hash, runtime_config, ephemeral_credentials, expires_at_epoch?}`; `401/403/404` permanent denial vs `5xx` backoff) — or **`FileAdmissionProvider`** / inline `runtime_config` when URL is unset | Custom Python `AdmissionProvider` (e.g., Dify Inner API) |
| **`ActorCallbackSink`** | **`WebhookActorCallbackSink`** (`KALY_CALLBACK_URL` + `KALY_CALLBACK_SECRET`, backed by durable `kaly_outbound_deliveries` + `OutboundCallbackWorker`, HMAC-SHA256 signed with `X-Kaly-Event-Id`) | Custom Python `ActorCallbackSink` |
| **`ModelGateway`** | **`DirectModelGateway`** (`pydantic-ai-slim`: OpenAI, Anthropic, Gemini, OpenAI-Compatible / LiteLLM) consuming ephemeral credentials | Custom host LLM proxy/billing gateway |
| **`ArtifactStore`** | **`S3ArtifactStore`** or **`LocalFsArtifactStore`** (`artifact://<uuidv7>`) | Custom host managed file service |
| **`TelemetrySink`** | **`OtelTelemetrySink`** (OTLP + Prometheus `/metrics`, graceful no-op when unconfigured) | Custom host telemetry/billing sink |

When needed by deep host integrations, `KALY_INTEGRATION=<entry_point_name | module:factory>` loads an `IntegrationAdapter` overriding any subset of the 5 `Protocol`s (no `host_asgi_app` hook).

---

## 4. Agent-Facing Runtime Tools (Strictly In-Process Native Tools)

Agents never see `KALY_API_TOKEN` or `/v3/*` HTTP endpoints. All built-in runtime tools execute in-process inside `kaly-worker` with non-forgeable `(namespace, resource_group_id, thread_id, fencing_token)` identity, two-phase `kaly_tool_effects`, and binary `allow | deny` `tool_policies`:

| Tool Category | Tools | Default Policy & Guardrails |
| --- | --- | --- |
| **Switchboard I/O** | `reply(source_id, content, attachments?)`, `list_sources()` | `allow` by default; `reply` enforces bound & `writable == true` in `kaly_switchboard_sources` fail-closed and writes `reply_committed` + `kaly_outbound_deliveries` atomically. Zero `deliver_draft`/`discard_draft`, zero `Channel` tools, zero built-in `spawn_subagent` tools. |
| **Mounted `Machine` Execution, Files, Liveness & Optional Processes** | `list_attached_machines()`, `machine_exec`, `machine_files_{read,write}`, `machine_keep_awake(duration_seconds, machine?)`, and (when Layer-3 enabled) `machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}` / `machine_terminal_{screen,tail}` | `allow` by default (subject to frozen per-session `tools` schema + `<machine_state_update>` Prompt deltas); strictly scoped to mounted `Machine`s resolved by `alias`, enforcing `capabilities ∩ mount.permissions ∩ tool_policies` fail-closed. |
| **Cross-Machine Artifact Bus** | `upload_artifact`, `download_artifact` | `allow` by default; scoped strictly to `(namespace, resource_group_id)` with SHA-256 verification. |
| **Policy-Gated Self-Service Tools** | `compact_context()`, `create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `machine_fork`, `machine_snapshot` | **`deny` by default**; when explicitly allowed in `runtime_config.tool_policies`, enforces `namespace` isolation while assigning any newly created/derived `Machine` or `Snapshot` strictly to the calling `Thread`'s `resource_group_id`. |
| **Upstream MCP Tools** | Configured `mcp_servers` in `runtime_config` | Connected directly by `kaly-worker` using ephemeral credentials from `AdmissionProvider`, gated by `kaly_tool_effects` and binary `allow \| deny` `tool_policies`. |
