# Kaly Runtime Design 05: Standalone Product Boundary and Interface Contracts (HTTP / WS / 5 Outbound SPIs)

Back to Kaly Overview: [README.md](./README.md) | Core Concepts: [concepts.md](./concepts.md) | Transport, MCP & OAR: [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) | Built-in StandaloneAdapter: [08-standalone-adapter-and-shared-plumbing.md](./08-standalone-adapter-and-shared-plumbing.md) | Global Decision Log: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-2 / LD-4 / LD-5 / LD-6 / LD-7 / LD-10 / LD-11 / LD-12 / LD-13**)

> **Boundary Scope**: This document defines the complete external contract exposed by **Kaly** as a **standalone Headless Persistent Agent Runtime** (external HTTP/WS API version **`v3`**), comprising four faces -- **"§1 Inbound HTTP Control API (`/v3/*`) + §2 Multiplexed `WS /v3/stream`"** (Host Control Plane), **"§3 Five Pluggable Outbound SPIs"** (Host Integration Plugins), **"§4 Agent-Facing Built-In Runtime Tools vs. Host-Only Surface"** (LLM / OAR Harness boundary), and **"§5 Channel Member Plane (`/v3/member/*`, Full-Duplex `WS /v3/member/stream`, and `packages/kaly_member` Python SDK)"** -- with zero hardcoded paths or coupling to any specific host platform.

---

## 1. Inbound HTTP Control API (Host Control Plane -> `kaly-gateway`)

All inbound control and query endpoints are served by the stateless `kaly-gateway` and uniformly protected by `Authorization: Bearer <API_TOKEN>` (fail-closed; standalone deployments can attach an API Key / JWT auth middleware at the edge, while host-integrated deployments run on an isolated private network).

### 1.1 `ResourceGroup` API (Lifecycle & Risk-Control Container)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/resource-groups` | Creates a flat logical `ResourceGroup` (optional `namespace: str = "default"`, optional `auto_wake_credit_limit: int \| null`, `credit_pool_group_id`) |
| `GET /v3/resource-groups/{group_id}` | Reads the group's logical status (`active \| retired`), current remaining `auto_wake_credits`, `auto_wake_credit_limit`, `credit_pool_group_id`, and `auto_wake_paused` circuit-breaker toggle |
| `GET /v3/resource-groups/{group_id}/channels` | Lists all `Channel`s owned by `group_id` together with their explicit `members` |
| `GET /v3/resource-groups/{group_id}/threads` | Lists all `Thread`s owned by `group_id` together with their status, `channel_memberships`, and `machines` |
| `POST /v3/resource-groups/{group_id}/credits` | Manually tops up `auto_wake_credits` / adjusts the cap when the optional energy bucket is enabled, or toggles the `auto_wake_paused` emergency kill switch (optionally cascading cancellation to active `Thread`s in the group) |
| `POST /v3/resource-groups/{group_id}/retire` | **Stage 2 business retirement (idempotent)**: marks the `ResourceGroup` retired, seals all owned `Channel`s to `archived` (rejects new member message writes, detaches `Thread` memberships on those channels without archiving peer-group `Thread`s, and sends a `retired` frame to affected `sub_id`s), force-stops owned active `Thread`s and transitions them to `archived` (detaching their memberships from peer `Channel`s without archiving peer `Channel`s, and emitting `cancelled`/`archived` facts via `ActorCallbackSink` / `WS /v3/stream`), marks owned `managed` `Machine`s as `retired` for Worker GC destruction (`retired -> destroyed`), synchronously marks owned `attached` `Machine`s as `detached` without touching external hosts, forcefully detaches all mounts pointing to owned `Machine`s, and **only unmounts without destroying or detaching** external `Machine`s borrowed cross-group by this group's `Thread`s; **preserves read-only message and event history** |

### 1.2 `Machine` API (Direct Operations on Managed & Attached Logical Machines)

Owned directly by a single owner `ResourceGroup`; purely logical view with underlying physical online/sleep state completely transparent:

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/resource-groups/{group_id}/machines` | Explicitly creates 1 logical `Machine` under the specified `ResourceGroup` (`backend_type: str` open string aligned with OpenSOL, `ownership_mode: managed \| attached = "managed"`, unified `source: null \| {"kind": "machine", "machine_id", "fidelity"} \| {"kind": "snapshot", "snapshot_id"}`, `access_mode: concurrent \| exclusive_shell`, optional `keep_awake_seconds`; rejects removed legacy fields with `422`) |
| `GET /v3/resource-groups/{group_id}/machines` | Lists logical statuses (`active \| retired \| destroyed \| detached`), `ownership_mode`, and mounted `thread_id` lists for all `Machine`s in the group |
| `GET /v3/machines/{machine_id}` | Reads logical details of a single `Machine` (`ownership_mode: managed \| attached`, `status: active \| retired \| destroyed \| detached`, `parent_machine_id`, `base_snapshot_id`, `access_mode`, `last_used_at`, `awake_until`, and normalized static `capabilities` including `opensol_raw`; **does not expose underlying physical online/sleep state and offers no synchronous live runtime-status query API**) |
| `POST /v3/machines/{machine_id}/fork` | First-class live fork endpoint (`Machine -> Machine`): accepts optional `fidelity: auto \| memory_and_fs \| filesystem_only` (default `"auto"`), optional same-`namespace` `target_resource_group_id` (`403 cross_namespace_forbidden` across namespaces), and optional `keep_awake_seconds`; returns the new `Machine` plus `actual_fidelity`. Fails closed with `400 unsupported` if requested fidelity is unsupported, or `409 machine_busy` if an active OAR Turn holds a `TransportTunnel` during `memory_and_fs` fork |
| `POST /v3/machines/{machine_id}/snapshots` / `DELETE /v3/snapshots/{snapshot_id}` | Creates or deletes a pure logical immutable fork point (`Snapshot`, decoupled from source `Machine` lifetime and reusable 1:N): accepts optional `fidelity: auto \| memory_and_fs \| filesystem_only` and returns `snapshot_id` + `actual_fidelity` (implementation-agnostic at the API/conceptual layer) |
| `POST /v3/machines/{machine_id}/exec` | Executes a controlled command directly on the `Machine` via OpenSOL Layer-2 `Connection` (supports bounded output caps and optional `keep_awake_seconds`; transparently wakes sleeping `managed` instances, maintains in-memory keepalive during execution, refreshes `last_used_at`, and executes via the Worker pool in production mode) |
| `POST /v3/machines/{machine_id}/keep-awake` | Optional bounded Layer-1 physical keep-awake endpoint (accepts `duration_seconds`, capped by `max_keep_awake_seconds`, `0` cancels; unsupported / `attached` backends honestly return `supported: false`; orthogonal to Layer-3 `ProcessManager`; corresponds to Agent tool `machine_keep_awake`) |
| `POST /v3/machines/{machine_id}/files/{list,read,write,upload,download}` | Directly browses, previews, writes, and streams files inside the `Machine`: routed via Tier-2 Machine daemon `/v1/files/*` (`os.Root` containment + full `list`) when enabled, or capability-gated OpenSOL `Connection.transfer` (honestly declaring `capabilities.files.supports_list = false`) when daemonless |
| `POST /v3/machines/{machine_id}/retire` | Idempotently retires a single `Machine` (`managed` -> `retired -> destroyed` via Worker GC; `attached` -> synchronously `detached` without touching the external host), automatically force-detaching all `kaly_thread_machines` mounts pointing to it (including external cross-group borrowers; overrides `awake_until`, without affecting peer `Machine`s or `Thread` histories in the same group) |

> Note: No `pause` / `resume` endpoints are exposed; callers simply issue operations on demand. Underlying physical `managed` instances are woken transparently and sleep via native inactivity TTL (`hibernate_on_idle`) or the Generalized Worker Idle Stopper (`ephemeral`) once no active keepalive remains.

### 1.3 `Thread` API (Standalone Logical Execution Identity, Mounting, and Execution Control)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/threads` | Creates a standalone orthogonal `Thread` inside an existing active `ResourceGroup` (`resource_group_id` required; optional opaque `profile_id` tag, optional `harness` config selecting `pydantic_ai` vs. Machine-hosted `oar`, optional standalone inline `runtime_config`, optional `low_max_defer_seconds: int \| null` & initial direct `sources: [{source_id, writable?, coalesce_low?, display_name?}]` registered on its `SwitchboardEndpoint("thread:<id>")`, optional transactional `channel_memberships: [{channel_id, role?, auto_wake?, wake_priority?, ambient_delivery?}]`, and optional initial `machine_mounts` including `is_execution_host`). Never implicitly creates a `Channel` or `ResourceGroup` |
| `GET /v3/threads/{thread_id}` | Reads the `Thread`'s current state (`idle \| running \| interrupted \| archived`), `resource_group_id`, optional `profile_id`, `last_seq`, `last_config_hash`, bound `Switchboard v1` `sources` (`source_id`, `writable`, `coalesce_low`, `sink_kind`), `low_max_defer_seconds`, M:N `channel_memberships`, and mounted `machines` list |
| `GET /v3/threads/{thread_id}/events?after_seq=...&limit=...&event_types=...&turn_id=...` | Pages through the faithful durable agent trajectory & control event stream (`input_ingested`, `context_injected`, `assistant_step`, `tool_call`, `tool_result`, `egress_held`, `reply_committed`, `turn_silent_done`, and lifecycle events) by monotonic `seq`, with optional `event_types` and `turn_id` filtering |
| `POST /v3/threads/{thread_id}/machines` | Mounts any active same-`namespace` `machine_id` onto the `Thread` (with a `Thread`-unique `alias`, `is_default`, optional `is_execution_host: bool` requiring `permissions = "rw"` with at most one per `Thread`, and `permissions: rw \| ro`). Cross-`namespace` mounts fail closed with `403 cross_namespace_forbidden` |
| `DELETE /v3/threads/{thread_id}/machines/{machine_id}` | Unmounts the specified `Machine` from the `Thread` (detaches only; does not destroy the `Machine`) |
| `POST /v3/threads/{thread_id}/inbox` | Convenience alias delegating to `POST /v3/switchboard/endpoints/thread:{thread_id}/inbox` (§1.4): enqueues a direct message onto `source_id` with `priority: "low" \| "normal" \| "high" = "normal"` without requiring any `Channel` |
| `POST /v3/threads/{thread_id}/poll` | Convenience alias delegating to `POST /v3/switchboard/endpoints/thread:{thread_id}/poll`: explicitly wakes an `idle` `Thread` to drain pending `Tier B` (`low`) items |
| `POST /v3/threads/{thread_id}/cancel` | Writes to `kaly_control_signals` + sends a Redis nudge: supports `mode: "cooperative" \| "force"` and an idempotent `reason` |
| `POST /v3/threads/{thread_id}/withdraw` | Delegates to `Switchboard v1` `withdraw` on `endpoint_id="thread:{thread_id}"`: accepts `{"inbox_id": str}`, `{"external_message_id": str}`, or `{"message_id": str}` (alias for `external_message_id`) and marks matching unconsumed `pending` items in `kaly_switchboard_inbox` as `withdrawn` |
| `POST /v3/threads/{thread_id}/compact` | Manually triggers context compaction (automatic threshold-based compaction is also supported) |
| `POST /v3/threads/{thread_id}/rebuild-context` | Explicitly discards the `Thread`'s current physical `Checkpoint` / `Harness Session` and builds a fresh baseline snapshot within the same `thread_id` via pragmatic best-effort projection from `kaly_thread_events` ([02-agent-loop.md](./02-agent-loop.md) §2.3), preserving `thread_id`, `Switchboard` sources, `channel_memberships`, and `Machine` mounts |
| `POST /v3/threads/{thread_id}/archive` | Archives an individual `Thread` so it can no longer be woken, retires its `SwitchboardEndpoint("thread:<thread_id>")`, deletes its `kaly_channel_members` rows, and detaches its `Machine` mounts (optional `retire_exclusive_machines: bool = false`). Joined `Channel`s remain `active` |

### 1.4 `Switchboard v1` Control Plane API (`source_id`-Isolated Inbox, Sources & Polling)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `GET /v3/switchboard/endpoints/{endpoint_id}`<br/>`PATCH /v3/switchboard/endpoints/{endpoint_id}` | Reads (`protocol_version="v1"`, `status`, `last_inbox_seq`, `max_consumed_inbox_seq`, `low_max_defer_seconds`, bound `sources`) or updates (`low_max_defer_seconds: int \| null`) a `SwitchboardEndpoint` (e.g. `"thread:th_..."`) |
| `POST /v3/switchboard/endpoints/{endpoint_id}/sources`<br/>`DELETE /v3/switchboard/endpoints/{endpoint_id}/sources?source_id=...` | Idempotently binds/updates (`{source_id, display_name?, writable=true, coalesce_low=true}`) or unbinds a direct `source_id` line on `Switchboard v1` (query-param `source_id` on `DELETE` safely supports colons/slashes in `source_id`) |
| `POST /v3/switchboard/endpoints/{endpoint_id}/inbox` | Enqueues a message onto `source_id` (`{source_id, priority: "low" \| "normal" \| "high" = "normal", content, sender?, idempotency_key?, external_message_id?, metadata?}`), auto-binding a default `direct` source when `source_id` starts with `"direct:"` if not yet bound, allocating `inbox_seq` and `due_at`, and returning `{inbox_id, inbox_seq, endpoint_id, source_id, priority, arrived_at, due_at, status}` |
| `POST /v3/switchboard/endpoints/{endpoint_id}/poll` | Explicitly triggers a wake on an `idle` endpoint to drain pending `Tier B` (`low`) items (`{woken: bool, pending_low_count: int}`) |
| `POST /v3/switchboard/endpoints/{endpoint_id}/withdraw` | Marks pending `kaly_switchboard_inbox` items matching `{"inbox_id": str}` or `{"external_message_id": str}` / `{"message_id": str}` as `withdrawn`, recomputing the endpoint's wake schedule |

### 1.5 `Channel` Control Plane API (Governance, Membership & Audit Queries)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/channels` | Creates a pure homogeneous `Channel` under the specified `ResourceGroup` (`dispatch_policy: targeted \| moderator \| broadcast`, default `"targeted"`; optional initial `members: [{actor_kind, actor_id, role?, auto_wake?}]`; zero built-in system members, zero `kind` distinction; `default_responder` is configured via `PATCH /v3/channels/{channel_id}` after writable members join). Publishes `membership_changed(action="joined")` to `member_control_key` for initial non-`thread` members |
| `GET /v3/channels/{channel_id}` / `PATCH /v3/channels/{channel_id}` | Reads (`members` with `role`, `auto_wake`, `last_consumed_seq`) or updates `dispatch_policy` / canonical `"kind:id"` `default_responder` (must match an active writable `auto_wake=true` member; archiving uses `POST /archive`, never `PATCH`) |
| `POST /v3/channels/{channel_id}/members` | Idempotently attaches or updates (`upsert`) a channel member (`actor_kind`, `actor_id`, `role: member \| moderator \| observer`, optional `auto_wake`, plus Switchboard-adapter settings `wake_priority: "normal" \| "high" = "normal"` and `ambient_delivery: "context_on_wake" \| "low" \| "none" = "context_on_wake"` for `actor_kind == "thread"`). Synchronizes `"channel:<channel_id>"` on `Switchboard v1` for `thread` members and publishes `membership_changed(action="joined")` to `member_control_key` for newly joined non-`thread` members |
| `DELETE /v3/channels/{channel_id}/members?actor_kind=...&actor_id=...` | Detaches a member edge from the `Channel` (clearing `default_responder` if referenced) while keeping both the `Channel` and any detached `Thread` `active`. Publishes `membership_changed(action="left")` to `member_control_key` for removed non-`thread` members (triggering immediate WS `revoked` termination and writable-cache eviction) |
| `GET /v3/channels/{channel_id}/messages?after_seq=...&limit=...&target_member=...` | Reads the channel's committed homogeneous message stream by `seq`, with optional canonical `"kind:id"` `target_member` filtering (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`) backed by GIN indexes |
| `POST /v3/messages/search` | Full-text search across Kaly messages scoped by `resource_group_ids` / `channel_ids` with optional canonical `"kind:id"` `target_member` filtering (zero `message_kinds`) |
| `POST /v3/channels/{channel_id}/archive` | Idempotently archives the specified `Channel` (no request body: sets `status = 'archived'`, seals writes, emits `retired` frames to connected `sub_id`s, and detaches `Thread` memberships on that channel **without archiving participating `Thread`s**) |

> **Message writes live on the Member Plane**: Control Plane `POST /v3/channels/{channel_id}/deliver` is **removed**. All external and host-proxied Channel message commits execute exclusively through `POST /v3/member/channels/{channel_id}/messages` (§5.2) using either a stateless `kmt_v1.*` member token or Control Plane On-Behalf-Of headers (`X-Kaly-Member` + `X-Kaly-Namespace`), unifying external members and internal `Thread`s onto the single `ChannelMemberService` pipeline.

### 1.6 Governance, Member Token Minting, and Ops

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `POST /v3/member-tokens` | **(`201`, Control Plane Bearer auth)**: Mints a stateless HMAC-SHA256 `kmt_v1.*` member token (`{namespace="default", actor_kind, actor_id, display_name?, ttl_seconds=3600}`, capped by `member_token_max_ttl_seconds`). Strictly rejects `actor_kind == "thread"` with `403 thread_impersonation_forbidden`. Never embeds per-channel permissions (live `kaly_channel_members` remains the sole authorization source) |
| `POST /v3/revocations` | Idempotently receives host-resolved lists of affected `resource_group_ids` / `thread_ids` / `channel_ids` for revocation (Kaly never looks up users): nudges lease-holding Workers via Redis to immediately abort or re-verify affected running `Thread`s, and sends per-subscription `revoked` frames to WS `sub_id`s matching the affected resources (without dropping the shared multiplexed connection) |
| `POST /v3/tombstones` | **Stage 3 physical purge fence (idempotent)**: accepts only native Kaly dimensions **`scope_type: namespace \| resource_group`** (host-level business concepts such as apps, agents, or users are resolved by the host into affected `resource_group_id`s before submission; multi-tenant hosts map workspace/tenant purge onto `scope_type = "namespace"`), blocking delayed callbacks from resurrecting state and driving Worker GC to permanently purge `Machine`s, historical records, and scoped callback rows |
| `GET /healthz` / `GET /readyz` | Stateless Gateway liveness probe and dependency readiness check (PostgreSQL / Redis connectivity and Worker queue health) |

---

## 2. Multiplexed WebSocket Real-Time Stream (`WS /v3/stream`, LD-1 / LD-10)

Kaly standardizes all runtime real-time stream observation on **WebSocket** (SSE is no longer used).

### 2.1 Integration Model (Supports Both Host Multiplexing Proxies and Standalone Direct Connections)

- `kaly-gateway` exposes the multiplexed `WS /v3/stream` endpoint: in host-integrated mode, a host edge WS gateway connects via a small number of multiplexed persistent connections; in standalone mode, clients or a custom edge auth layer can connect directly.
- **Single deduplication state machine**: The state machine -- "subscribe and buffer Redis first -> backfill `replay_event` from PostgreSQL for `seq > after_seq` -> emit `replay_end` -> deduplicate and seamlessly switch to `live_event` + `execution_step` + `ephemeral_delta`" -- is implemented exactly once in `kaly-gateway`. Upstream services never connect directly to Kaly's DB or Redis.

### 2.2 Standard Frame Protocol

```json
// Upstream -> Gateway
{ "type": "subscribe", "sub_id": "s1", "target": { "kind": "channel | thread | resource_group", "id": "ch_..." }, "after_seq": 42, "include_ephemeral": true, "include_execution_steps": false }
{ "type": "unsubscribe", "sub_id": "s1" }
{ "type": "ping", "ts": 1797313500000 }

// Gateway -> Upstream
{ "type": "replay_event", "sub_id": "s1", "seq": 43, "event": { "...": "Committed durable record (Member-pure ChannelMessage or ThreadEvent)" } }
{ "type": "replay_end", "sub_id": "s1", "last_seq": 48 }
{ "type": "live_event", "sub_id": "s1", "seq": 49, "event": { "...": "Newly persisted durable fact; advances cursor" } }
{ "type": "execution_step", "sub_id": "s1", "thread_id": "th_1", "thread_seq": 12, "turn_id": "t_1", "causation_message_id": "msg_...", "event": { "...": "Execution step for turns with origin_channel_id == channel_id (plus auto_wake_blocked targeting channel_id)" } }
{ "type": "ephemeral_delta", "sub_id": "s1", "from": { "kind": "thread | bot | ...", "id": "..." }, "stream_id": "str_019...", "part_index": 0, "delta": { "kind": "text_delta | reset | abort", "text": "...", "reason": "..." } }
{ "type": "error", "sub_id": "s1", "code": "cursor_expired | not_found | revoked | retired | slow_subscription", "message": "..." }
{ "type": "pong", "ts": 1797313500000 }
```

> Control operations (`cancel` / `withdraw`) and committed message writes (`POST /v3/member/channels/{id}/messages` or `POST /v3/switchboard/endpoints/{id}/inbox`) always use idempotent HTTP REST endpoints as their primary contract. On Channel subscriptions, `ephemeral_delta` frames are strictly Member-pure (keyed by `(from, stream_id, part_index)` with `delta.kind` in `text_delta | reset | abort`, carrying zero `thread_id`/`turn_id`). When `target.kind == "channel"` and `include_execution_steps = true` on Control Plane `WS /v3/stream`, the Gateway forwards execution steps for runs triggered from `source_id == "channel:<channel_id>"` (plus `auto_wake_blocked` targeting `channel_id`) without leaking `thinking_delta`. `target.kind == "thread"` streams the complete faithful `ThreadEvent` trajectory (`input_ingested`, `context_injected`, `assistant_step`, `tool_call`, `tool_result`, `egress_held`, `reply_committed`, `turn_silent_done`, and lifecycle facts) plus all Thread `ephemeral_delta` kinds including `thinking_delta`, direct-source `ephemeral_delta` (with `endpoint_id`, `source_id`, `stream_id`), and committed direct-source `switchboard_reply` frames.

### 2.3 Backpressure and Revocation Isolation Constraints

1. **Per-connection and per-subscription backpressure**:
   - Outbound buffers on a shared persistent connection are isolated per `sub_id`: a single slow subscription emits `error(sub_id, code="slow_subscription")` so the upstream proxy disconnects only that end client with `4008 slow_consumer`, **without dragging down other healthy subscriptions on the same multiplexed connection**;
   - Only when the entire connection itself builds severe backlog is it disconnected with `4008 slow_consumer` to reconnect.
2. **Revocation and retirement never drop shared connections**:
   - Upon receiving `POST /v3/revocations`, `retire`, or `tombstones`, `kaly-gateway` sends `error(sub_id, code="revoked | retired")` and unsubscribes only the `sub_id`s matching the affected resources, **never closing the entire upstream multiplexed connection with `4003`**.
3. **Standard Close Code conventions**:
   - `1001 going_away`: Graceful handoff during Gateway rolling deployments;
   - `4001 unauthorized`: Authentication failure;
   - `4003 permission_revoked`: End-client permissions revoked (triggered toward the end client by the edge auth layer);
   - `4008 slow_consumer`: Outbound queue full; the client reconnects with its latest persisted `seq` for lossless catch-up;
   - `4010 cursor_expired`: `after_seq` has been pruned by cold-data retention policies; the client must re-fetch a snapshot.

---

## 3. Five Pluggable Outbound SPIs (`kaly-worker` -> Host Adapter)

Core Kaly code (Loop, `SwitchboardEgressGate`, Router, `Machine`) never couples directly to any host platform paths or proprietary protocols; instead, it obtains external capabilities through **5 standard Python `Protocol` interfaces (Outbound SPIs)**:

| Outbound SPI (`Protocol`) | Core Responsibility & Method Contract | Standalone Default (`StandaloneAdapter`) | External Host Custom Adapter |
| --- | --- | --- | --- |
| **`AdmissionProvider`** | Performs admission validation before waking a `Thread` or renewing a long turn (`purpose: "wake" \| "renew"`); returns the effective `runtime_config`, deterministic `config_hash`, and short-lived runtime credentials held exclusively in Worker memory (any host-side version release or pinning policy is resolved inside the adapter); distinguishes permanent denials (`401/403/404` -> `admission_denied`) from transient failures (`5xx` -> exponential backoff) | Local static profile manifest, inline `runtime_config` from `POST /v3/threads`, or a custom host webhook | Validates host permissions, resolves host-managed config versions/pinning policies, and mints short-lived runtime credentials via the host's control plane |
| **`ModelGateway`** | Executes streaming LLM inference calls and returns unified token usage; also backs the `/llm/*` loopback proxy on `TransportTunnel` for `Machine`-hosted OAR harnesses ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §1.2, §3.4) | Direct connections to OpenAI / Anthropic / Gemini / LiteLLM (natively supported by `pydantic-ai-slim`) | Routes through the host's unified model hosting and billing gateway |
| **`ArtifactStore`** | Issues pre-signed upload/download URLs and immutable generic `artifact_uri` identifiers for managed files shared across independent `Machine`s (also exposed over `/artifacts/*` and `/mcp/runtime`) | S3 / MinIO / local object storage | Routes through the host's managed file service (e.g., a custom managed URI scheme) |
| **`ActorCallbackSink` & Tool Tunnel** | Notifies the host when a `Thread` driven by an external orchestrator reaches a terminal state or emits `handoff`; plugs upstream MCP servers (`/mcp/ext/{server_id}`) and optional host-specific reverse HTTP services (`/host/*`) into the standalone `TransportTunnel` scoped per `(thread, machine)` ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §1-2) | Standard webhook callbacks + Streamable HTTP MCP Server / upstream MCP proxy | Resumes host-side orchestration / external-actor pause points + mounts host-specific reverse HTTP / tool routes under `/host/*` and `/mcp/ext/*` |
| **`TelemetrySink`** | Batch-reports application-level tracing spans and `Machine` / token usage metering events | Standard OpenTelemetry OTLP Exporter + Prometheus metrics | Feeds back into host tracing and billing/monitoring aggregation |

### 3.1 Startup-Configurable Integration Plugin Loading (`KALY_INTEGRATION`)

`apps/kaly/server` defines all 5 Outbound SPI `Protocol`s and `IntegrationAdapter` container in `kaly.spi.protocols`, and **never statically imports any host integration package**. At startup, `kaly.spi.loader` resolves `KALY_INTEGRATION` using two mechanisms:

1. **Named Python entry point** (group `kaly.integrations`):
   - `KALY_INTEGRATION=standalone` (default) -> built-in `kaly.spi.standalone:build_adapter`;
   - `KALY_INTEGRATION=<name>` -> any installed host integration package declaring a `<name>` entry point under `kaly.integrations`;
2. **Explicit import path**: `KALY_INTEGRATION=<module.path:factory>` for custom hosts without entry-point packaging.

This preserves a strictly acyclic dependency graph: host integration packages implement `kaly.spi` `Protocol`s without coupling Kaly core to any host platform, while host applications connect to Kaly strictly as an external HTTP/WS service.

---

## 4. Host Control Plane API vs. Agent-Facing Runtime Tools (`Native Tools` & `/mcp/runtime`)

Agents (LLMs and Machine-hosted OAR harnesses) **never** receive `KALY_API_TOKEN` and **never** call `/v3/*` HTTP Control API endpoints directly (**LD-5 / LD-6**). Instead, any Kaly capability exposed to a running `Thread` is served exclusively through `kaly-worker`'s in-process runtime tool surface — bound as native tools for Worker-hosted `pydantic-ai` loops, and exposed as the **`/mcp/runtime`** Streamable HTTP MCP Server over `TransportTunnel` for Machine-hosted OAR harnesses ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §2.2).

Every agent-invoked runtime tool call automatically inherits its non-forgeable caller identity from Worker memory (`TunnelContext(namespace, resource_group_id, thread_id, fencing_token)`) and passes through `SwitchboardEgressGate`, two-phase `kaly_tool_effects`, binary `allow | deny` `tool_policies`, and `auto_wake_credits` enforcement.

**Tool stability & Prompt state injection invariant ([04-machine-and-stub.md](./04-machine-and-stub.md) §3.1)**: Canonical `Machine` tool families are mapped declaratively from OpenSOL capability facets, but **the `tools` JSON Schema sent to the LLM remains frozen within an active `Thread`/`Checkpoint` session** to maximize KV Prompt Cache hit rates. Whenever mounted `Machine`s, `rw`/`ro` permissions, statuses, or capabilities change (`last_machine_state_digest` delta), Kaly injects a concise `<machine_state_update>` block into the Turn input and enforces `machine.capabilities ∩ mount.permissions ∩ tool_policies` fail-closed at execution time.

### 4.1 Strictly Host-Only Control Surface (Never Exposed to Agents)

Operations that alter trust/security boundaries, override anti-loop budgets, or destroy resources beyond the calling `Thread`'s scope belong **solely** to the Host Control Plane (`/v3/*` + `WS /v3/stream`):

| Capability Group | Host-Only `/v3/*` Endpoints | Security Invariant |
| --- | --- | --- |
| **`ResourceGroup` & Anti-Loop Governance** | `POST /v3/resource-groups`, `.../credits`, `.../retire` | Agents cannot escape into new groups, refill `auto_wake_credits`, disable `auto_wake_paused`, or retire an entire `ResourceGroup` |
| **System Governance & Stream Observation** | `POST /v3/revocations`, `POST /v3/tombstones`, `WS /v3/stream`, `GET /healthz\|readyz` | Host-level revocation, physical purge fences, and multiplexed observation streams |
| **Input Withdrawal & Context Reset** | `POST /v3/threads/{id}/withdraw`, `.../rebuild-context` | An Agent cannot withdraw unconsumed human input or forcibly discard its Checkpoint without host direction |
| **Channel Governance & Membership Edges** | `POST /v3/channels`, `PATCH /v3/channels/{id}`, `POST/DELETE /v3/channels/{id}/members`, `.../archive` | Agents cannot self-join arbitrary channels, alter `dispatch_policy` / `auto_wake`, or archive multi-party channels |
| **Cross-Group `ResourceGroup` Target Ownership** | Cross-group `target_resource_group_id` on `POST /v3/machines/{id}/fork`, direct provisioning into another `ResourceGroup` via `POST /v3/resource-groups/{other_rg}/machines` | Agents can never assign newly created or derived `Machine`s / `Snapshot`s to another `ResourceGroup` (all agent-created/derived resources belong strictly to `ctx.resource_group_id`); policy-gated `Machine` runtime tools (§4.3) are default-denied via `ToolPolicy` and, when explicitly allowed, enforce `ctx.namespace` as the sole isolation boundary |

### 4.2 Standard Agent-Facing Runtime Tools (Scoped to Active `Thread`)

Exposed by default (subject to mounted `Machine`s and `runtime_config.tool_policies`) over Worker Native Tools and `/mcp/runtime`:

| Capability Domain | Underlying Runtime Operation | Agent Tool Surface | Enforced Runtime Guardrails |
| --- | --- | --- | --- |
| **Switchboard v1 Messaging, Egress & Source Discovery** | `SwitchboardEgressGate` & `kaly_switchboard_sources` (zero `Channel` coupling inside `Thread`) | `reply(source_id, content, attachments?)`, `deliver_draft(draft_id, source_id)`, `discard_draft(draft_id)`, `list_sources()` (alongside plain-text `@to: <source_id>` / single-writable-source default / `DONE`) | Routed strictly through `SwitchboardEgressGate` -> registered `SwitchboardReplySink` (**LD-3**); writes require a bound writable `SwitchboardSource` (`writable == true`), `list_sources()` returns `{endpoint_id, sources: [{endpoint_id, source_id, display_name, writable, coalesce_low, sink_kind, sink_config, created_at, updated_at}]}` via `serialize_switchboard_source` (bound `source_id` lines only), every call enforces `fencing_token`, and built-in `Channel` room-query tools are excluded from the core `Thread` tool catalog |
| **Same-Group Subagent / Actor Orchestration** | Same-group standalone `Thread` creation & pairwise `Channel` delivery | `spawn_subagent(...)`, `deliver_actor(...)` | Strictly scoped to the calling `Thread`'s own `ResourceGroup`; returns immediate non-blocking handles (**LD-2**); decrements `auto_wake_credits`; runs `AdmissionProvider` on wake |
| **Mounted `Machine` Execution, Files, Liveness & Optional Processes** | `exec`, `files/*`, `keep-awake`, optional OpenSOL Layer-3 `ProcessManager` | `list_attached_machines()`, `machine_exec` / `remote_machine_exec`, `machine_files_{list,read,write}`, `machine_keep_awake(duration_seconds, machine?)`, and (when Layer-3 capability family is enabled) `machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}` / `machine_terminal_{screen,tail}` | Restricted to `Machine`s already mounted on the calling `Thread` (resolved by `alias`, enforcing `capabilities ∩ mount.permissions ∩ tool_policies` fail-closed); `keep-awake` capped by `max_keep_awake_seconds`; 0-mount lazy creation only provisions 1 same-group default `managed` `Machine` when enabled in `runtime_config` |
| **Cross-Machine Artifact Bus** | `ArtifactStore` SPI | `upload_artifact`, `download_artifact` | Bound strictly to `TunnelContext.namespace` and `resource_group_id` with size/SHA-256 verification |

### 4.3 Policy-Gated Optional Agent Tools (Off by Default; Opt-In via `runtime_config`)

The following runtime self-service tools are **disabled by default** (`tool_policies` defaults to `"deny"`) and exposed only when explicitly enabled in the `Thread`'s `runtime_config` (governed by binary `allow | deny` `tool_policies`):

| Optional Agent Tool | Underlying Runtime Operation | Mandatory Scope & Safety Guardrails |
| --- | --- | --- |
| **`cancel_subagent(thread_id, mode?, reason?)`** | `POST /v3/threads/{id}/cancel` | Restricted strictly to same-group child `Thread`s spawned by the calling `Thread` |
| **`compact_context()`** | `POST /v3/threads/{id}/compact` | Allows long-running Agents to explicitly trigger `TieredCompaction` on their own `Thread` |
| **Policy-Gated `Machine` Lifecycle, Mount & Derivation Tools (`POLICY_GATED_RUNTIME_TOOLS`)**: `create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `machine_fork`, `machine_snapshot` | `POST /v3/resource-groups/{ctx.rg}/machines`, `POST/DELETE /v3/threads/{id}/machines`, `POST /v3/machines/{id}/retire`, `POST /v3/machines/{id}/fork`, `POST /v3/machines/{id}/snapshots` | Default-denied via `ToolPolicy`; when explicitly allowed, **`ctx.namespace` is the sole isolation boundary** (same-`namespace` cross-`ResourceGroup` machines may be attached, detached, retired, forked, or snapshotted, while cross-`namespace` targets fail closed with `cross_namespace_forbidden`). Any newly created or derived `Machine` or `Snapshot` is always owned by `ctx.resource_group_id`, and `machine_fork` / `machine_snapshot` honor fail-closed `ForkFidelity` and `409 machine_busy` guardrails |

---

## 5. Channel Member Plane (`/v3/member/*`, Full-Duplex `WS /v3/member/stream`, and `packages/kaly_member`)

External Channel participants (`user`, `bot`, `workflow`, etc.) interact with Kaly strictly through a **Member-pure contract** that exposes zero Kaly-internal runtime primitives (`ResourceGroup`, `Thread`, `Turn`, `execution_step`, or anti-loop credit/block internals). Internal `Thread`s (via `ChannelSwitchboardSink` behind `SwitchboardEgressGate`) and external members share the identical `ChannelMemberService` domain core.

### 5.1 Member Authentication (`MemberPrincipal`, Header-Only, LD-1 / LD-6)

Every `/v3/member/*` HTTP request and `WS /v3/member/stream` upgrade resolves `MemberPrincipal(namespace, actor_kind, actor_id, display_name)` strictly from HTTP / upgrade headers (never URL query strings):

1. **Stateless HMAC-SHA256 member token**: `Authorization: Bearer kmt_v1.<claims_b64url>.<sig_b64url>` minted by Control Plane `POST /v3/member-tokens` (`claims = {"ns", "ak", "ai", "dn"?, "exp"}`, signed with `KALY_MEMBER_SIGNING_SECRET` or domain-separated `HMAC-SHA256(api_token, b"kaly-member-token-v1")`).
2. **Control Plane On-Behalf-Of (OBO) delegation**: Control Plane `Authorization: Bearer <KALY_API_TOKEN>` (or open dev mode when unset) paired with `X-Kaly-Member: <actor_kind>:<actor_id>`, optional `X-Kaly-Namespace` (default `"default"`), and optional `X-Kaly-Display-Name`.

**Security invariants**:
- `actor_kind == "thread"` is unconditionally rejected at token minting, token verification, and OBO header resolution with HTTP `403 thread_impersonation_forbidden` (WS close `4003`).
- Per-channel permissions are never embedded in tokens; `kaly_channel_members` is checked live on every HTTP, WebSocket, and webhook operation.

### 5.2 Member Plane HTTP Endpoints (`/v3/member/*`, All Requests `extra="forbid"`)

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `GET /v3/member/channels` | Lists joined Channels (`channel_id`, `status`, `dispatch_policy`, `default_responder`, `role`, `auto_wake`, `last_consumed_seq`, `last_seq`, timestamps; omits `resource_group_id` and `namespace`) |
| `GET /v3/member/channels/{channel_id}` | Reads Member-pure Channel metadata plus active `members` roster (`403 channel_access_forbidden` if not joined) |
| `GET /v3/member/channels/{channel_id}/messages` | Read-only pagination (`after_seq=0`, `limit=100`, `unread_only=false`, `woken_only=false`) |
| `POST /v3/member/messages/search` | Full-text search (`query`, `channel_id?`, `woken_only=false`, `limit=50`, `offset=0`) hard-scoped to joined Channels |
| `POST /v3/member/channels/{channel_id}/ack` | Monotonically advances `last_consumed_seq` (`GREATEST(last_consumed_seq, LEAST(:seq, channel.last_seq))`) |
| `POST /v3/member/channels/{channel_id}/deltas` | Publishes an outbound `ephemeral_delta` (`stream_id`, `kind: "text_delta" \| "reset" \| "abort"`, `text?`, `reason?`, `part_index=0`) after verifying active writable membership (`403 channel_write_forbidden` for `observer`s) |
| `POST /v3/member/channels/{channel_id}/messages` | Commits a `ChannelMessage` (`content`, `to: list[str] = []`, `reply_to?`, `stream_id?`, `priority_hint?: "low" \| "normal" \| "high"`, `display_name?`, `idempotency_key?`, `metadata={}`) with `from` bound to `MemberPrincipal`, returning HTTP `200` `{message, message_id, channel_id, seq, created, woken_members}` |
| `PUT /v3/member/callback`<br/>`GET /v3/member/callback`<br/>`DELETE /v3/member/callback` | Upserts (`{target_url, mode: "wake" \| "all", channel_ids?}`, with SSRF host validation via `KALY_MEMBER_CALLBACK_ALLOWED_HOSTS`), reads, or deletes the member's zero-delay signed webhook registration |

### 5.3 Full-Duplex Member Plane WebSocket (`WS /v3/member/stream`)

Shares `_StreamConnection`'s replay, deduplication, and per-`sub_id` backpressure engine with `WS /v3/stream` while enforcing strict Member-plane boundaries:

```json
// Client -> Gateway
{ "type": "subscribe", "sub_id": "s_ch", "target": { "kind": "channel", "id": "ch_..." }, "after_seq": "unread", "woken_only": false, "include_ephemeral": true }
{ "type": "subscribe", "sub_id": "s_mem", "target": { "kind": "membership" } }
{ "type": "publish_delta", "channel_id": "ch_...", "stream_id": "str_...", "part_index": 0, "kind": "text_delta | reset | abort", "text": "...", "reason": "..." }
{ "type": "unsubscribe", "sub_id": "s_ch" }
{ "type": "ping", "ts": 1797313500000 }

// Gateway -> Client
{ "type": "replay_event", "sub_id": "s_ch", "seq": 43, "event": { "...": "Canonical MessageEnvelope" } }
{ "type": "replay_end", "sub_id": "s_ch", "last_seq": 48 }
{ "type": "live_event", "sub_id": "s_ch", "seq": 49, "event": { "...": "Canonical MessageEnvelope" } }
{ "type": "ephemeral_delta", "sub_id": "s_ch", "from": { "kind": "bot", "id": "reviewer" }, "stream_id": "str_...", "part_index": 0, "delta": { "kind": "text_delta", "text": "..." } }
{ "type": "membership_event", "sub_id": "s_mem", "action": "joined | left", "channel_id": "ch_..." }
{ "type": "error", "sub_id": "s_ch", "code": "revoked | retired | channel_access_forbidden | channel_write_forbidden | invalid_request | ...", "message": "..." }
{ "type": "pong", "ts": 1797313500000 }
```

- **Strict isolation**: `include_execution_steps` is rejected with `invalid_request` (`extra="forbid"`), and `execution_step` frames are never emitted.
- **Dynamic membership & revocation**: `channel` subscriptions listen on both `channel_stream_key(channel_id)` and `member_control_key(principal)` before PG replay; `membership_changed(action="left")` terminates the `sub_id` with `error(sub_id, code="revoked")` and immediately evicts the connection's bounded per-connection writable TTL cache (`member_ws_writable_cache_ttl_seconds = 5.0`, max 256 entries) used by upstream `publish_delta`.

### 5.4 Standalone Zero-Kernel-Dependency Python Member SDK (`packages/kaly_member`)

Published as standalone workspace package `kaly-member` depending strictly on `httpx`, `websockets`, and `pydantic` (zero imports of `kaly`, `kapy`, `kapy_integration`, or `opensol`):

- **`MemberCredentials`**: `.from_token(member_token)` and `.on_behalf_of(api_token=..., actor_kind=..., actor_id=..., namespace="default", display_name=None)`.
- **`MemberClient`**: Async context manager with pooled/injected `httpx.AsyncClient` and a single bounded `seen_message_ids` LRU cache (`max_dedup_cache_size=4096`) shared across streaming and webhook dispatch:
  - HTTP helpers: `list_channels()`, `get_channel()`, `read_messages()`, `search_messages()`, `ack()`, `send_message()`, `emit_delta()`, `set_callback()`, `get_callback()`, `delete_callback()`.
  - **`stream_reply(...) -> OutboundReplyStream`**: Generates `stream_id`, coalesces `.write(chunk)` over the attached `WS /v3/member/stream` (transparently falling back to HTTP `/deltas` when unconnected), supports `.reset(reason=...)`, auto-emits `abort` on unhandled exceptions after emitting deltas, and commits `POST /v3/member/channels/{id}/messages(stream_id=...)` on clean exit.
  - **Unified Handlers & Dual Execution Drivers**: `@client.on_wake` and `@client.on_message` receive `MessageContext(client, channel_id, message, trigger)` with `ctx.reply(...)` / `ctx.stream_reply(...)` auto-defaulting `reply_to = ctx.message.message_id`. Driven either by **`run_stream(...)`** (persistent full-duplex `WS /v3/member/stream` with dynamic `membership` subscription, `after_seq="unread"`, reconnect cursor tracking, and optional `auto_ack`) or **`dispatch_webhook(...)`** (constant-time `X-Kaly-Signature`/`X-Kaly-Timestamp` verification + shared `message_id` deduplication with `run_stream`).
