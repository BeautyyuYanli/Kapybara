# Proposal: VoltAgent Egress Gate, Message Router, and Stateless HTTP/WS Gateway (Wave 2 / N4)

## 1. Scope and File Ownership

Implement Wave 2 / Node N4 (`voltagent-egress-and-gateway`) inside `apps/voltagent/server`, strictly scoped to:

- `apps/voltagent/server/src/voltagent/egress/**`
- `apps/voltagent/server/src/voltagent/gateway/**`
- `apps/voltagent/server/tests/test_egress_*.py`
- `apps/voltagent/server/tests/test_gateway_*.py`

Existing Wave 1 modules (`storage/**`, `spi/**`, `config.py`, `app.py`, `pyproject.toml`, `tests/conftest.py`) and sibling Wave 2 packages (`machine/**`, `transport/**`, `loop/**`, `worker/**`) remain untouched. All HTTP `/v3/*` routes and `WS /v3/stream` frames maintain wire compatibility with `apps/kapy/backend/src/kapy/voltagent_client/{http.py,ws.py}` and `apps/kapy/backend/src/kapy/api/proxy_routes.py`.

---

## 2. Package Layout and Public Exports

### 2.1 `voltagent.egress`

- `egress/router.py`:
  - `ActorRef`, `MessageContent`, `DeliverInput`, `PostCommitNotification`, `DeliveryResult`
  - `MessageRouter`
  - `serialize_channel_message(msg: ChannelMessage) -> dict[str, Any]`
  - `serialize_thread_event(event: ThreadEvent) -> dict[str, Any]`
- `egress/gate.py`:
  - `TurnEgressState` (`STREAMING_TEXT`, `HOLDING_FOR_TOOL`, `FLUSHED`, `ABORTED`)
  - `FirstLineFilterState` (`HEADER_BUFFERING`, `STREAMING_AUTHORIZED`, `SILENT_SUPPRESS`, `VIOLATION_HOLD`)
  - `StagedDraft`, `TurnStreamFilter`, `ExecutionStepResult`, `EgressGate`
- `egress/__init__.py`: re-exports the public classes, enums, dataclasses, and serialization helpers.

### 2.2 `voltagent.gateway`

- `gateway/errors.py`: `GatewayHTTPError`, `register_exception_handlers(app)`
- `gateway/auth.py`: `verify_bearer_token`, `require_gateway_auth`, `authenticate_ws_upgrade`
- `gateway/machine_dispatch.py`:
  - `MACHINE_RPC_REQUEST_QUEUE = "voltagent:machine_rpc:requests"`
  - `machine_rpc_reply_key(request_id: str) -> str`
  - `MachineRpcMethod`, `MachineRpcRequest`, `MachineRpcError`, `MachineRpcResponse`
  - `MachineCommandDispatcher` (runtime-checkable async `Protocol`)
  - `RedisMachineCommandDispatcher`
  - `UnconfiguredMachineCommandDispatcher`
- `gateway/schemas.py`: Pydantic v2 request/response DTOs for all `/v3/*` endpoints
- `gateway/deps.py`: `GatewayDependencies`, FastAPI dependency helpers
- `gateway/stream.py`:
  - Standard close codes (`WS_CLOSE_GOING_AWAY = 1001`, `WS_CLOSE_UNSUPPORTED_DATA = 1003`, `WS_CLOSE_UNAUTHORIZED = 4001`, `WS_CLOSE_FORBIDDEN = 4003`, `WS_CLOSE_SLOW_CONSUMER = 4008`, `WS_CLOSE_CURSOR_EXPIRED = 4010`)
  - `GatewayStreamRegistry`
  - `ws_stream_router` (`WS /v3/stream`)
- `gateway/routes_resource_groups.py`: `/v3/resource-groups*`
- `gateway/routes_channels.py`: `/v3/channels*`
- `gateway/routes_threads.py`: `/v3/threads*`
- `gateway/routes_machines.py`: `/v3/resource-groups/{group_id}/machines`, `/v3/machines*`, `/v3/snapshots/{snapshot_id}`
- `gateway/routes_governance.py`: `/v3/messages/search`, `/v3/revocations`, `/v3/tombstones`, `/v3/artifacts/blob/{token}`, `/healthz`, `/readyz`, `/metrics`
- `gateway/router.py`: `create_gateway_router(deps)`, `register_gateway(app, deps)`
- `gateway/__init__.py`: re-exports `GatewayDependencies`, `GatewayStreamRegistry`, `MachineCommandDispatcher`, `RedisMachineCommandDispatcher`, `UnconfiguredMachineCommandDispatcher`, `MACHINE_RPC_REQUEST_QUEUE`, `machine_rpc_reply_key`, `MachineRpcRequest`, `MachineRpcResponse`, `MachineRpcError`, `create_gateway_router`, `register_gateway`.

---

## 3. Egress Subsystem Design (`voltagent.egress`)

### 3.1 `MessageRouter` (`egress/router.py`)

`MessageRouter` implements the cold-contract N:1 channel bus and anti-loop rules (Design 03 §4–5, LD-11) on top of N1 `voltagent.storage.repositories`:

1. **Transactional Persistence (Write-Ahead Durable Log)**:
   - `deliver(session: AsyncSession, payload: DeliverInput, *, now: datetime | None = None) -> DeliveryResult` operates strictly inside the caller's transaction (flush-only, never committing) and returns `DeliveryResult` containing persisted records plus `post_commit_events: tuple[PostCommitNotification, ...]`.
   - Calls `repositories.append_channel_message(...)` to lock the channel, enforce `channel_retired` / `TombstonedError` / optional `expected_thread_fencing`, allocate monotonic `seq`, and optionally write the atomic zero-local-wake `actor_signal` outbound mirror in `mirror_source_channel_id`.
   - On `idempotency_key` replay (`created=False`), returns immediately with empty `deliveries`, empty `woken_thread_ids`, and empty `post_commit_events`.

2. **Target Resolution & Routing Rules**:
   - Loads `voltagent_channel_members` for `channel_id` and resolves candidate `Thread` rows.
   - **No self-echo**: always filters out `target_thread_id == from_id` when `from_kind == "thread"`.
   - **Targeted delivery (`to_kind == "thread"` or explicit `target_thread_id`)**:
     - Resolves the target `Thread` and enforces `target_thread.channel_id == channel_id` (else `ConflictError(..., code="invalid_state")` or `NotFoundError`).
     - If `target_thread.status == "archived"`, raises `ConflictError(..., code="target_archived")` without resurrecting it.
     - Delivers strictly to that Thread regardless of channel role (`member`, `moderator`, or `direct`), unless self-echo.
   - **Channel-wide delivery (`to_kind == "channel"`)**:
     - Eligible routing pool is strictly `voltagent_channel_members` rows with `actor_kind == "thread"` and `role in ("member", "moderator")`. `direct` Threads are never woken by channel-wide messages. Archived Threads are skipped silently.
     - Mention extraction combines explicit `payload.mentions` with `@<token>` tokens parsed from `body_text` matching active eligible `thread_id` (also accepting `@thread:<id>`) or a unique `profile_id` on the channel.
     - `dispatch_policy == "mention_only"` (default): wakes matched mentioned eligible Threads; if none matched and `origin == "user"` and `channel.default_responder` is an active eligible member (not self), wakes `[channel.default_responder]`; otherwise wakes 0 Threads.
     - `dispatch_policy == "moderator"`: if `from_kind == "thread"` and sender holds role `"moderator"` on the channel and mentions matched, wakes those mentioned eligible Threads; otherwise wakes all active `"moderator"` Threads (excluding self).
     - `dispatch_policy == "broadcast"`: wakes all active `member | moderator` Threads (excluding self).

3. **Human Credit Reset vs. Non-Human Anti-Loop Deduction (LD-11)**:
   - When `origin == "user"`: calls `repositories.reset_auto_wake_credits(session, channel.resource_group_id)` so human ingress resets `auto_wake_credits` to `auto_wake_credit_limit` on the group's `credit_pool_group_id`, and proceeds to enqueue wake deliveries without deducting credits.
   - When `origin != "user"`: for each candidate wake target, calls `repositories.decrement_auto_wake_credit(session, target_thread.resource_group_id)`.
     - If `allowed=False` (`auto_wake_paused` or `auto_wake_exhausted`): skips `InboxDelivery` for that target and appends a durable `message_kind="system"` notice (`from_kind="system"`, `from_id="router"`, `to_kind="channel"`, `to_id=channel_id`, `origin="automation"`) with `metadata_json={"event": reason, "target_thread_id": tid, "remaining_credits": ..., "causation_message_id": primary.message_id}`, recording it for post-commit `live_event` publication.
     - If `allowed=True` and `remaining_credits is not None and remaining_credits <= 2`: records `budget_hints[tid] = remaining_credits`.

4. **Delivery `when` Semantics**:
   - Enqueues `InboxDelivery(target_thread_id=tid, channel_message_id=primary.message_id, delivery_kind="message", input_id=payload.input_id, when=payload.when)` via `repositories.enqueue_inbox_delivery` (which sets `has_pending_work=True` and `wake_requested_at`).
   - `when == "now"`: queues a post-commit Redis `steer` nudge to `thread_control_key(tid)` and a wake nudge to `WAKE_CHANNEL`.
   - `when == "interrupt"`: queues a post-commit Redis `interrupt` nudge to `thread_control_key(tid)` and a wake nudge to `WAKE_CHANNEL` (without synthesizing `ControlSignal(kind="cancel")`, which has turn-abort semantics rather than in-turn interrupt-and-merge semantics).
   - `when in ("after_turn", "when_idle")`: queues wake nudge to `WAKE_CHANNEL` only.

5. **Post-Commit Redis Fan-Out**:
   - `publish_notifications(result: DeliveryResult) -> None` publishes all recorded `PostCommitNotification`s after the caller commits PostgreSQL:
     - `live_event` frames to `channel_stream_key(channel_id)` for the primary message, any anti-loop system notices, and (on `mirror_source_channel_id`) any outbound mirror message.
     - `wake` nudges to `WAKE_CHANNEL`.
     - `steer`/`interrupt` nudges to `thread_control_key(tid)`.
   - Redis publish errors are logged and never roll back committed PG state.

### 3.2 `EgressGate` (`egress/gate.py`)

`EgressGate` mediates harness text streaming, execution steps, draft staging, and final message commits between Thread Loops and `MessageRouter`:

1. **4-State Turn Streaming Lifecycle (`TurnEgressState`)**:
   - `STREAMING_TEXT`: active turn streaming ephemeral deltas to Redis `channel_stream_key`.
   - `HOLDING_FOR_TOOL`: paused during tool execution while emitting persisted `execution_step` events.
   - `FLUSHED`: terminal committed state after `commit_chat_message`; rejects further deltas, holds, or aborts with `ConflictError(..., code="invalid_state")`.
   - `ABORTED`: terminal aborted state after `abort_turn`; rejects further deltas, holds, or commits (`abort_turn` itself is idempotent).
   - Turn states are tracked in a bounded LRU `OrderedDict` (`max_tracked_turns`, default 1024) so long-lived worker processes never accumulate unbounded terminal state in memory.

2. **4-State First-Line Addressing Filter (`TurnStreamFilter` / `FirstLineFilterState`, Design 03 §1.3–1.4)**:
   - Standalone per-turn stream filter class for direct plain-text harness output:
     - `HEADER_BUFFERING`: skips leading whitespace, buffers up to `128` UTF-8 bytes or first `\n` without emitting any chat deltas.
     - Transitions to `STREAMING_AUTHORIZED(target)` upon matching `@to: <kind>:<id>` verified against authorized targets, or under `addressing_mode="implicit_default_recipient"` (strictly when channel has 1 active `member` Thread + 1 `chat_user` and no other active Threads or `external_sender` rows) once output cannot begin with `@to:` or `DONE`. Strips the first line before releasing body deltas.
     - Transitions to `SILENT_SUPPRESS` on exact `DONE` (marking violation if non-whitespace body follows).
     - Transitions to `VIOLATION_HOLD` on missing/invalid/unauthorized header or >128 bytes without newline; stages the full body as a `StagedDraft(draft_id, content)` with zero chat-channel emission.

3. **Write-Ahead Transaction Contract & Core Methods on `EgressGate`**:
   - Every PG-writing method (`emit_execution_step`, `deliver_draft`, `reply_to`, `commit_chat_message`) takes a single `auto_commit: bool = True` parameter:
     - When `auto_commit=True`: flushes PG writes, calls `await session.commit()`, and ONLY THEN publishes post-commit Redis notifications (strictly preventing uncommitted ghost events).
     - When `auto_commit=False`: flushes PG writes without committing and without publishing; returns the result object carrying `post_commit_events` so the caller commits and calls `await gate.publish(result)`.
   - `emit_text_delta(channel_id, thread_id, turn_id, delta, *, part_index=0) -> bool`:
     - Enforces non-terminal turn state, sets state to `STREAMING_TEXT`, and publishes `{"type": "ephemeral_delta", "channel_id": channel_id, "thread_id": thread_id, "turn_id": turn_id, "part_index": part_index, "delta": {"kind": "text_delta", "text": delta}}` to Redis `channel_stream_key(channel_id)` ONLY (zero PG writes, zero `seq` allocation).
   - `hold_for_tool(turn_id) -> TurnEgressState`:
     - Transitions non-terminal turn to `HOLDING_FOR_TOOL`.
   - `emit_execution_step(session, *, channel_id, thread_id, expected_token, turn_id, event_type, payload, causation_message_id=None, auto_commit=True) -> ExecutionStepResult`:
     - Transitions turn to `HOLDING_FOR_TOOL`, persists `ThreadEvent` via `repositories.append_thread_event(session, ...)` under `fencing_token`, and schedules post-commit publication of `execution_step` to `channel_stream_key(channel_id)` and `live_event` to `thread_events_key(thread_id)`.
   - `stage_draft(turn_id, content, *, draft_id=None) -> StagedDraft` & `discard_draft(turn_id, draft_id) -> bool`:
     - Manages turn-scoped staged drafts for `VIOLATION_HOLD` zero-rewrite recovery.
   - `deliver_draft(session, *, channel_id, thread_id, turn_id, content=None, draft_id=None, to_kind="channel", to_id=None, expected_token=None, metadata=None, attachments=None, auto_commit=True) -> DeliveryResult`:
     - Supports both promoting a staged `draft_id` and bounded direct draft publication with explicit `content`.
     - Enforces per-turn draft count cap (`max_drafts_per_turn`, default 5) and UTF-8 byte size cap (`max_draft_bytes`, default 256 KiB), raising `ConflictError(..., code="draft_limit_exceeded")` or `ValueError` on overflow.
     - Enforces cross-channel authorization (`same namespace` + explicit `external_sender` membership on target channel, setting `mirror_source_channel_id` automatically when crossing channels).
     - Routes via `MessageRouter.deliver(...)` with `turn_id` in `metadata_json`.
   - `reply_to(session, *, source_channel_id, thread_id, turn_id, to_kind, to_id, content, expected_token=None, attachments=None, metadata=None, message_kind="chat", origin="automation", auto_commit=True) -> DeliveryResult`:
     - Synchronous tool egress with cross-channel authorization and atomic outbound mirroring.
   - `commit_chat_message(session, *, channel_id, thread_id, turn_id, content, metadata=None, attachments=None, to_kind="channel", to_id=None, message_kind="chat", origin="automation", expected_token=None, causation_id=None, correlation_id=None, idempotency_key=None, auto_commit=True) -> DeliveryResult`:
     - Rejects already `FLUSHED` or `ABORTED` turns, enforces cross-channel authorization if needed, injects `turn_id` into `metadata_json`, routes via `MessageRouter.deliver(...)`, marks turn `FLUSHED`, cleans up staged drafts for `turn_id`, and (when `auto_commit=True`) commits and publishes `live_event` carrying `turn_id` so clients cleanly clear ephemeral draft buffers.
   - `abort_turn(channel_id, thread_id, turn_id, reason="aborted") -> TurnEgressState`:
     - Idempotent if already `ABORTED`; raises `ConflictError` if already `FLUSHED`.
     - Clears staged drafts, transitions turn to `ABORTED`, and publishes terminal `ephemeral_delta` (`delta={"kind": "turn_aborted", "reason": reason}`) to `channel_stream_key(channel_id)` and `thread_events_key(thread_id)`.

---

## 4. Stateless HTTP/WS Gateway Design (`voltagent.gateway`)

### 4.1 Authentication & Error Translation

- **Bearer Auth (`gateway/auth.py`)**:
  - When `deps.api_token` is configured (non-empty), every `/v3/*` HTTP route except `PUT|GET /v3/artifacts/blob/{token}` requires `Authorization: Bearer <token>` verified via `hmac.compare_digest`. Failure returns HTTP `401` (`{"code": "unauthorized", "message": "..."}`) with `WWW-Authenticate: Bearer`.
  - When `deps.api_token` is `None`/empty, auth passes.
  - `/healthz`, `/readyz`, `/metrics` are unauthenticated ops endpoints.
  - `WS /v3/stream` inspects the HTTP upgrade `Authorization` header (never query params); unauthorized upgrades accept, send `{"type": "error", "code": "unauthorized", "message": "..."}`, and close with `4001`.
- **Exception Mapping (`gateway/errors.py`)**:
  - `NotFoundError` -> `404`
  - `ForbiddenError` -> `403`
  - `TombstonedError` -> `410` (registered before `ConflictError`)
  - `FencingError` -> `409`
  - `ConflictError` -> `409`
  - `ValueError` -> `422`
  - `GatewayHTTPError` -> `exc.status_code`
  - `StorageError` -> `500`
  - All error responses use `{"code": str, "message": str, "details"?: dict}` (compatible with `VoltAgentHTTPClient._extract_error_detail`).

### 4.2 Direct Machine Command Dispatcher (`gateway/machine_dispatch.py`)

Decouples stateless `MODE=gateway` processes from Worker-owned OpenSOL/transportd backends (which have zero inbound listening ports):

- **Redis RPC Envelope & Keys**:
  - Request queue: `MACHINE_RPC_REQUEST_QUEUE = "voltagent:machine_rpc:requests"`
  - Reply list key: `machine_rpc_reply_key(request_id) -> f"voltagent:machine_rpc:reply:{request_id}"`
  - `MachineRpcRequest(request_id, method, payload, timeout_seconds, created_at_epoch)`
  - `MachineRpcResponse(request_id, ok, result, error)` where `MachineRpcError(status_code, code, message, details)`
- **`MachineCommandDispatcher` Protocol**:
  - Async methods: `create_machine`, `exec_machine`, `list_files`, `read_file`, `write_file`, `upload_file`, `download_file`, `keep_awake`, `create_snapshot`, `delete_snapshot`, `retire_machine`.
- **`RedisMachineCommandDispatcher`**:
  - `RPUSH` serialized `MachineRpcRequest` onto `MACHINE_RPC_REQUEST_QUEUE`, then `BLPOP` on `machine_rpc_reply_key(request_id)` with configurable timeout.
  - Timeout -> `GatewayHTTPError(504, "machine_rpc_timeout", ...)`.
  - Structured worker error -> raises `GatewayHTTPError(err.status_code, err.code, err.message, details=err.details)`.
  - Binary payloads (`upload_file` request bytes and `download_file` response bytes) are base64-encoded inside JSON envelopes and bounded by `max_binary_bytes` (default 16 MiB; exceeding raises `GatewayHTTPError(413, "payload_too_large", ...)`).
- **`UnconfiguredMachineCommandDispatcher`**:
  - Raises `GatewayHTTPError(503, "machine_worker_unavailable", ...)` when no dispatcher is wired.

### 4.3 Complete `/v3/*` HTTP Routes & Kapy Compatibility

Every route in `apps/kapy/backend/src/kapy/voltagent_client/http.py` and `design/voltagent/05-interfaces.md` §1 is implemented:

1. **ResourceGroups (`routes_resource_groups.py`)**:
   - `POST /v3/resource-groups`
   - `GET /v3/resource-groups/{group_id}`
   - `POST /v3/resource-groups/{group_id}/credits` (supports `auto_wake_credit_limit`, `auto_wake_credits`, `auto_wake_paused`, `cascade_cancel_running`; nudges cancelled threads via Redis after commit)
   - `POST /v3/resource-groups/{group_id}/retire` (Stage 2: runs `repositories.retire_resource_group`, commits, nudges cancelled threads, publishes Redis `retired` control frames for affected channels/threads, and best-effort dispatches `retire_machine` for owned retired machines without failing if dispatcher returns 503/504 since Worker GC guarantees physical destruction; channels remain read-only)
2. **Channels (`routes_channels.py`)**:
   - `POST /v3/channels` (returns `channel_id` and `resource_group_id` for Kapy bookmark sync)
   - `GET /v3/channels/{channel_id}` (includes explicit `members`)
   - `PATCH /v3/channels/{channel_id}` (`exclude_unset` preserves omitted fields vs explicit `null`)
   - `POST /v3/channels/{channel_id}/members`, `PATCH /v3/channels/{channel_id}/members`, `DELETE /v3/channels/{channel_id}/members` (`DELETE` accepts either JSON body or query params `actor_kind` & `actor_id` to match Kapy's proxy)
   - `POST /v3/channels/{channel_id}/deliver` (accepts canonical `MessageEnvelope` with `from`, optional `to` defaulting to `channel:<channel_id>`, `content: {text, attachments}`, `message_kind`, `origin`, `when`, `idempotency_key`, `input_id`, `causation_id`, `correlation_id`, `metadata`, `mentions`, `target_thread_id`; routes via `MessageRouter`, commits, then publishes Redis notifications)
   - `GET /v3/channels/{channel_id}/messages` (`after_seq`, `limit`, repeated or comma-separated `message_kinds`)
   - `POST /v3/channels/{channel_id}/archive` (archives channel + cascade-archives attached threads, optional `retire_exclusive_machines`, publishes Redis `retired` control frames and cancel nudges)
3. **Threads (`routes_threads.py`)**:
   - `POST /v3/threads` (auto-creates RG and/or primary Channel when omitted; sets `default_responder` when auto-creating a channel with `channel_role="member"`; mounts optional initial `machine_mounts`; returns `thread_id`, `channel_id`, `resource_group_id`, mounts, pending actions)
   - `GET /v3/threads/{thread_id}` (returns logical status, watermarks, mounted `machines` joined with `base_snapshot_id`/`backend_type`/`status`, and active `pending_actions`)
   - `GET /v3/threads/{thread_id}/events` (`after_seq`, `limit`)
   - `POST /v3/threads/{thread_id}/machines` & `DELETE /v3/threads/{thread_id}/machines/{machine_id}`
   - `POST /v3/threads/{thread_id}/cancel` (`mode: cooperative | force`, `reason`; persists `ControlSignal(kind="cancel")` + Redis control nudge)
   - `POST /v3/threads/{thread_id}/withdraw` (`input_id`; withdraws unconsumed `InboxDelivery`)
   - `POST /v3/threads/{thread_id}/compact` (`ControlSignal(kind="compact", wake_thread=True)` + Redis control & wake nudges)
   - `POST /v3/threads/{thread_id}/rebuild-context` (`ControlSignal(kind="rebuild_context", wake_thread=True)` + Redis control & wake nudges)
   - `POST /v3/threads/{thread_id}/archive` (`archive_channel_if_last`, optional `retire_exclusive_machines`; publishes Redis `retired` control frames and cancel nudge if running)
   - `POST /v3/threads/{thread_id}/actions/{action_id}/{approve,deny,cancel}` (verifies ownership and `pending` state; resolves `PendingAction`; for `approve`/`deny`, enqueues high-priority `InboxDelivery` (`execute_approved_action` / `action_denied`, `priority=100`, `when="now"`) and wakes via `WAKE_CHANNEL` + `thread_control_key`; for `cancel`, resolves to `cancelled`, writes `ControlSignal(kind="cancel", payload_json={"mode": "cooperative", "reason": "action_cancelled", "action_id": action_id})`, and nudges `thread_control_key`)
4. **Machines & Snapshots (`routes_machines.py`)**:
   - `POST /v3/resource-groups/{group_id}/machines` (validates active RG, dispatches `create_machine`, persists logical `Machine`)
   - `GET /v3/resource-groups/{group_id}/machines` (lists logical `Machine`s + `mounted_thread_ids`)
   - `GET /v3/machines/{machine_id}` (logical metadata only; no physical power/sleep state)
   - `POST /v3/machines/{machine_id}/exec` (validates active machine, dispatches `exec_machine`, refreshes `last_used_at` and optional `awake_until`)
   - `POST /v3/machines/{machine_id}/keep-awake` (clamps `duration_seconds` to `max_keep_awake_seconds`, dispatches `keep_awake`, updates `awake_until` when `supported=True`)
   - `POST /v3/machines/{machine_id}/files/{list,read,write}` (validates active machine, dispatches, refreshes `last_used_at`)
   - `POST /v3/machines/{machine_id}/files/upload` (accepts raw bytes body + required `?path=` query param, matching Kapy's `upload_machine_file`; dispatches `upload_file`, refreshes `last_used_at`)
   - `POST /v3/machines/{machine_id}/files/download` (accepts JSON `{"path": "..."}` or `?path=`; dispatches `download_file`, returns raw `Response` preserving `Content-Type` and `Content-Disposition`)
   - `POST /v3/machines/{machine_id}/snapshots` & `DELETE /v3/snapshots/{snapshot_id}`
   - `POST /v3/machines/{machine_id}/retire` (persists logical retirement + detaches mounts + commits + best-effort dispatches `retire_machine`)
5. **Search, Governance, Artifacts & Ops (`routes_governance.py`)**:
   - `POST /v3/messages/search` (delegates directly to fail-closed `repositories.search_channel_messages`)
   - `POST /v3/revocations` (resolves affected threads/channels, inserts `ControlSignal(kind="revocation_check")`, commits, nudges Workers via `thread_control_key`, publishes Redis `revoked` control frames for affected channels/threads)
   - `POST /v3/tombstones` (Stage 3: writes `Tombstone` via `repositories.create_tombstone`, retires all active `ResourceGroup`s in the scope via `repositories.retire_resource_group` so owned channels/threads are sealed and owned machines stay in `status="retired"` with `machine_ref` intact for Worker GC destruction, commits PG first, then purges artifacts via `artifact_store.purge_scope(scope_type=..., scope_id=...)` if wired, nudges cancelled threads, and publishes Redis `revoked` control frames for active streams)
   - `PUT /v3/artifacts/blob/{token}` & `GET /v3/artifacts/blob/{token}` (exempt from Bearer auth; HMAC-verifies token via `LocalFsArtifactStore.verify_blob_token`, enforces `max_artifact_bytes`, writes/reads immutable blobs via `anyio.to_thread.run_sync`, returns `409` on duplicate upload, `404` if missing or non-local store)
   - `GET /healthz`, `GET /readyz` (pings PG + Redis; `503` if degraded), `GET /metrics` (calls `render_prometheus_metrics(deps.metrics)`).

### 4.4 Multiplexed WebSocket Stream (`gateway/stream.py`)

`WS /v3/stream` implements Design 05 §2:

1. **Client Frames**:
   - `{"type": "subscribe", "sub_id": "...", "target": {"kind": "channel|thread|resource_group", "id": "..."} | "channel:<id>|thread:<id>|resource_group:<id>", "after_seq": 0, "include_ephemeral": true, "message_kinds": [...], "include_execution_steps": false}`
   - `{"type": "unsubscribe", "sub_id": "..."}`
   - `{"type": "ping", "ts": ...}` -> `{"type": "pong", "ts": ...}`
   - Binary frames -> send `{"type": "error", "code": "unsupported_frame", "message": "..."}` and close with `1003`.
2. **Lossless DB Replay -> Redis Live Handoff**:
   - Validate target existence and tombstone status (`not_found`, `revoked`).
   - Check unfiltered `MIN(seq)` when `after_seq > 0` (for `channel` / `thread`): if `min_seq > after_seq + 1`, emit `error(sub_id, code="cursor_expired")` without subscribing.
   - Open Redis `pubsub` subscription FIRST (`channel_stream_key` for channel, `thread_events_key` for thread, or active group `channel_stream_key`s for `resource_group`) and await subscription confirmation before querying PG, buffering live frames in memory during replay.
   - Replay PG rows (`seq > after_seq` ordered by `seq ASC`, applying `message_kinds` filter for channel subscriptions) as `replay_event`, advancing `last_seq` (or per-channel `last_seq_by_channel` for `resource_group` subscriptions so independent channel sequence spaces never collide).
   - Emit `replay_end` carrying `last_seq`. If target was already `archived`/`retired`, emit `error(sub_id, code="retired")` and stop this subscription cleanly.
   - Drain buffered live frames and continue consuming Redis live stream:
     - `live_event`: drop any frame with `seq <= watermark` (strict zero-dup handoff!), advance watermark, enforce `message_kinds`.
     - `execution_step`: forward only when `include_execution_steps=True` (does not mutate channel `last_seq`).
     - `ephemeral_delta`: forward only when `include_ephemeral=True` (does not mutate `last_seq`).
     - `subscription_control` (`revoked` | `retired`): emit `error(sub_id, code=...)` and terminate only this `sub_id` without dropping sibling subscriptions on the shared multiplexed connection.
3. **Backpressure, Revocation & Graceful Shutdown**:
   - Per-subscription bounded buffer (`ws_sub_queue_size`): overflow emits `error(sub_id, code="slow_subscription")` and cancels that subscription without dragging down healthy sibling subscriptions.
   - Per-connection bounded outbound queue (`ws_conn_queue_size`) drained by a single writer coroutine: overflow closes the connection with `4008` (`slow_consumer`).
   - `GatewayStreamRegistry` tracks active connections and subscription counts (synchronizing `deps.metrics.ws_active_subscriptions`), exposes `close_all_going_away()` (graceful shutdown sending `1001 going_away`), and exports standard WS close codes (`1001`, `1003`, `4001`, `4003`, `4008`, `4010`).

### 4.5 Assembly Entry Point (`gateway/router.py` & `gateway/deps.py`)

`create_gateway_router(deps: GatewayDependencies) -> APIRouter` builds the combined HTTP + WS router, and `register_gateway(app: FastAPI, deps: GatewayDependencies) -> GatewayStreamRegistry` registers exception handlers, attaches `app.state.gateway_deps`, includes the router, and returns `deps.stream_registry` so Wave 3 N8 (`app.py`) integrates `MODE=gateway` and `MODE=all` with a single call.
