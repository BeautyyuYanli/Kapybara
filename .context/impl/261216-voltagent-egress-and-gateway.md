# Implementation Report: VoltAgent Egress Gate, Message Router, and Stateless HTTP/WS Gateway (Wave 2 / N4)

## 1. Interfaces and Contracts

### 1.1 `voltagent.egress`
Exported from `voltagent.egress`:
- **`MessageRouter`** (`deliver`, `publish_notifications`, `redis`) with `ActorRef`, `MessageContent`, `DeliverInput`, `PostCommitNotification`, `DeliveryResult`, `serialize_channel_message`, and `serialize_thread_event`.
  - Cold-contract N:1 channel bus validating `to.id == channel_id` on channel-wide delivery and `target_thread.channel_id == channel_id` on targeted delivery.
  - Enforces idempotency replay (`created=False`, zero duplicate deliveries or Redis notifications), no self-echo (`target != from`), `archived` target rejection (`ConflictError(code="target_archived")`) for targeted delivery vs. silent skipping on channel-wide routing, `member | moderator` vs. `direct` isolation, `mention_only` / `moderator` / `broadcast` dispatch policies, `@mention` resolution (`@thread_id`, `@thread:<id>`, unique `@profile_id` with email boundary lookbehind), human ingress credit reset (`origin == "user"`), and non-human atomic `decrement_auto_wake_credit` with durable `message_kind="system"` notices (`auto_wake_paused` / `auto_wake_exhausted`) and `budget_hints` when remaining credits `<= 2`.
  - Supports `when="now"` (Redis `steer` nudge + `WAKE_CHANNEL`), `when="interrupt"` (Redis `interrupt` nudge + `WAKE_CHANNEL`, without synthesizing `ControlSignal(kind="cancel")`), and `when in ("after_turn", "when_idle")` (`WAKE_CHANNEL` only).
- **`EgressGate`** & **`TurnStreamFilter`** with `TurnEgressState` (`STREAMING_TEXT`, `HOLDING_FOR_TOOL`, `FLUSHED`, `ABORTED`), `FirstLineFilterState` (`HEADER_BUFFERING`, `STREAMING_AUTHORIZED`, `SILENT_SUPPRESS`, `VIOLATION_HOLD`), `StagedDraft`, `ExecutionStepResult`, and `is_implicit_default_eligible`.
  - `emit_text_delta` publishes `ephemeral_delta` strictly to Redis `channel_stream_key` with zero PostgreSQL writes and zero `seq` allocation.
  - `hold_for_tool` and `emit_execution_step` persist fenced `ThreadEvent`s via N1 repositories and publish `execution_step` to `channel_stream_key` and `live_event` to `thread_events_key`.
  - `deliver_draft` supports both `draft_id` promotion and bounded direct draft publication guarded by `max_drafts_per_turn` and `max_draft_bytes`; `reply_to` and `commit_chat_message` enforce same-namespace + `external_sender` authorization for cross-channel targets with atomic outbound `actor_signal` mirroring and inject `turn_id` into `metadata_json` so clients clear ephemeral draft buffers.
  - `abort_turn` idempotently transitions turns to `ABORTED` and emits terminal `ephemeral_delta` (`kind="turn_aborted"`) to channel and thread topics.

### 1.2 `voltagent.gateway`
Exported from `voltagent.gateway`:
- **Assembly**: `GatewayDependencies`, `create_gateway_router(deps)`, `register_gateway(app, deps)`, `register_exception_handlers(app)`, `GatewayHTTPError`, `GatewayStreamRegistry`, `ws_stream_router`.
  - `register_gateway(app, deps)` attaches exception handlers, binds `app.state.gateway_deps`, mounts all HTTP `/v3/*`, ops, artifact blob, and `WS /v3/stream` routes, and returns `deps.stream_registry` for graceful `SIGTERM` drain.
  - `create_gateway_router(deps)` binds fallback dependencies via Starlette `HTTPConnection` (covering both HTTP and WebSocket scopes); callers mounting it directly must also call `register_exception_handlers(app)`.
- **Auth & Error Mapping**:
  - Optional constant-time `Authorization: Bearer <api_token>` across all `/v3/*` HTTP routes except HMAC-authenticated `PUT|GET /v3/artifacts/blob/{token}` and ops endpoints (`/healthz`, `/readyz`, `/metrics`).
  - `WS /v3/stream` authenticates strictly via the HTTP upgrade `Authorization` header (never query params), closing unauthorized upgrades with `error(code="unauthorized")` and close code `4001`.
  - Domain error translation: `TombstonedError -> 410`, `FencingError -> 409`, `ConflictError -> 409`, `NotFoundError -> 404`, `ForbiddenError -> 403`, `StorageError -> 500`, `ValueError -> 422`, `RequestValidationError -> 422` (JSON-encoded via `jsonable_encoder`), `GatewayHTTPError -> status_code`.
- **Direct Machine Command Dispatcher (for Wave 3 N8 Worker Integration)**:
  - `MachineCommandDispatcher` async `Protocol` (`create_machine`, `exec_machine`, `list_files`, `read_file`, `write_file`, `upload_file`, `download_file`, `keep_awake`, `create_snapshot`, `delete_snapshot`, `retire_machine`).
  - `RedisMachineCommandDispatcher`, `UnconfiguredMachineCommandDispatcher` (`503 machine_worker_unavailable`), `MACHINE_RPC_REQUEST_QUEUE = "voltagent:machine_rpc:requests"`, `machine_rpc_reply_key(request_id)`, and frozen Pydantic v2 models `MachineRpcMethod`, `MachineRpcRequest`, `MachineRpcResponse`, `MachineRpcError`.
  - Enforces configurable RPC timeout (`504 machine_rpc_timeout`), Worker error status/code propagation, and `max_binary_bytes` (`413 payload_too_large`) on base64-encoded upload/download payloads (`content_b64`).
- **HTTP Control API (`/v3/*`) & Ops**:
  - Wire-compatible with Kapy's `VoltAgentHTTPClient` and `/api/*` proxy, covering all ResourceGroup, Channel (including `POST`/`PATCH`/`DELETE /members` with `member_id` inference and body/query support, repeated/comma-separated `message_kinds`, canonical and shorthand `deliver`), Thread (including auto-created RG/Channel, machine mount/unmount, `cancel`, `withdraw`, `compact`, `rebuild-context`, `archive`, and `actions/{approve,deny,cancel}`), Machine & Snapshot (short pre-RPC and post-RPC sessions, orphan VM retirement on post-RPC create failure, raw binary upload/download), Message Search, Revocations, Tombstones, LocalFs HMAC Artifact Blobs (`PUT|GET /v3/artifacts/blob/{token}`), `/healthz`, `/readyz` (`503` when PG or Redis is degraded), and `/metrics`.
- **Multiplexed WebSocket Stream (`WS /v3/stream`)**:
  - Accepts both object `{"kind": ..., "id": ...}` and compact `"kind:id"` subscribe targets for `channel`, `thread`, and `resource_group`.
  - Exports close codes `WS_CLOSE_GOING_AWAY = 1001`, `WS_CLOSE_UNSUPPORTED_DATA = 1003`, `WS_CLOSE_UNAUTHORIZED = 4001`, `WS_CLOSE_FORBIDDEN = 4003`, `WS_CLOSE_SLOW_CONSUMER = 4008`, `WS_CLOSE_CURSOR_EXPIRED = 4010`.

## 2. Data Models, Storage, and Transaction Invariants

- **Write-Ahead Durable Log + Live Fan-Out**:
  - `MessageRouter.deliver` is strictly flush-only inside the caller's `AsyncSession`; Redis fan-out occurs only after caller commit via `publish_notifications`.
  - `EgressGate` PG-writing methods expose a single `auto_commit: bool = True` contract: when `True`, PostgreSQL commits before in-memory turn state advances and before Redis publication; when `False`, only `flush()` occurs and callers commit before invoking `gate.publish(result)`.
- **No Stale Identity-Map Reads Before Locking**:
  - Pre-validation queries preceding `FOR UPDATE` repository calls in `MessageRouter`, `EgressGate`, and Gateway routes use scalar column projections so Wave 1 locking queries always observe fresh PostgreSQL values (`last_seq`, `status`, `fencing_token`).
  - Machine RPC routes never hold open PostgreSQL transactions across `MachineCommandDispatcher` calls.
- **Stage 2 / Stage 3 Fencing**:
  - `POST /v3/resource-groups/{id}/retire` and `POST /v3/machines/{id}/retire` commit logical retirement in PG first and best-effort dispatch `retire_machine` without failing if the dispatcher is unavailable.
  - `POST /v3/tombstones` writes the tombstone fence and retires active ResourceGroups in scope (keeping `Machine` rows in `status="retired"` with `machine_ref` intact for Worker GC destruction), commits PG first, then purges artifacts via `ArtifactStore.purge_scope` and broadcasts Redis `revoked` control frames.

## 3. Lifecycles and Externally Observable Behavior

- **`EgressGate` Turn Lifecycle**: Turns transition through `STREAMING_TEXT`, `HOLDING_FOR_TOOL`, `FLUSHED`, and `ABORTED` inside a bounded LRU (`max_tracked_turns`) so long-running Workers do not retain unbounded state; terminal turns reject further mutations (`abort_turn` is idempotent). `EgressGate` inherits `router.redis` automatically when `redis` is omitted.
- **`WS /v3/stream` Replay-to-Live Handoff & Isolation**:
  - Subscribes to Redis Pub/Sub and buffers live events *before* querying PostgreSQL, re-checks tombstone/retirement status post-subscribe, replays `seq > after_seq`, emits `replay_end` (with `last_seq_by_channel` for `resource_group`), and drops buffered/live duplicates with `seq <= watermark` while enforcing `message_kinds`, `include_ephemeral`, and `include_execution_steps`.
  - Per-subscription buffer overflow emits `error(sub_id, code="slow_subscription")` and terminates only that subscription; Redis pump disconnect/error emits `error(sub_id, code="stream_interrupted")`; connection-level outbound backlog closes the socket with `4008 slow_consumer`; binary frames emit `unsupported_frame` and close with `1003`; `GatewayStreamRegistry.close_all_going_away()` drains all active sockets with `1001 going_away` and keeps `voltagent_ws_active_subscriptions` synchronized.
