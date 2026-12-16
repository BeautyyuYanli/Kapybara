# VoltAgent Wave 3 / Node N8: Single-Thread Agent Loop Kernel, Multi-Replica Worker Pool, and Mode-Split Runtime Wiring

## 1. Scope and Boundaries

This proposal specifies the implementation of Wave 3 / Node N8 (`voltagent-loop-and-worker`) inside `apps/voltagent/server`:

- **Primary write scope**:
  - `apps/voltagent/server/src/voltagent/loop/**` — Single-thread persistent Agent Loop kernel (`checkpoint.py`, `pending_actions.py`, `tools.py`, `oar_driver.py`, `runner.py`, `__init__.py`).
  - `apps/voltagent/server/src/voltagent/worker/**` — Direct Machine RPC dispatcher/consumer, multi-replica claim pool, and leader-elected maintenance (`machine_rpc.py`, `pool.py`, `maintenance.py`, `__init__.py`).
  - `apps/voltagent/server/src/voltagent/config.py` — Additive optional Worker/Gateway settings with safe defaults (preserving every existing field).
  - `apps/voltagent/server/src/voltagent/app.py` — Complete production wiring for `VOLTAGENT_MODE=gateway`, `VOLTAGENT_MODE=worker` (zero inbound TCP ports), and `VOLTAGENT_MODE=all`.
  - `apps/voltagent/server/tests/test_loop_*.py`, `test_worker_*.py`, `test_e2e_*.py`.
- **Untouched boundaries**:
  - No modifications to `packages/**`, `apps/kapy/**`, `apps/voltagent/transportd/**`, or `uv.lock`.
  - No breaking changes to Wave 1 (`storage`, `spi`) or Wave 2 (`egress`, `gateway`, `machine`, `transport`).

---

## 2. Configuration Additions (`src/voltagent/config.py`)

`VoltAgentSettings` retains all existing fields unchanged and adds only the runtime settings required by Worker/Gateway wiring and design contracts under the `VOLTAGENT_` environment prefix (component-local tuning such as maintenance sweep interval, RPC reply timeout, and artifact size caps stay as constructor defaults):

| Setting | Type & Default | Purpose |
| --- | --- | --- |
| `worker_id` | `str \| None = None` | Explicit Worker replica identifier; auto-generated (`wk_<id>`) when omitted |
| `worker_concurrency` | `int = 8` (`ge=1`) | Maximum concurrent leased Threads (and default `MachineRpcWorker` concurrency) per Worker |
| `worker_poll_interval_seconds` | `float = 1.5` (`gt=0`) | Fallback DB claim poll interval when Redis wake nudges are absent |
| `worker_drain_grace_seconds` | `float = 30.0` (`ge=0`) | Graceful `SIGTERM` wait before interrupting in-flight turns as `worker_draining` |
| `worker_health_file` | `str \| None = None` | Optional local file path touched atomically on every Worker loop tick for portless Docker `HEALTHCHECK` |
| `worker_requeue_reaped_threads` | `bool = True` | Whether reaped expired-lease Threads re-enter the wake queue automatically |
| `machine_idle_stop_ttl_seconds` | `int = 900` (`ge=1`) | Default inactivity threshold for the Generalized Worker Idle Stopper |
| `max_keep_awake_seconds` | `int = 3600` (`ge=1`) | Upper cap for bounded `keep-awake` requests in Gateway and Worker |
| `machine_local_root` | `str \| None = None` | Default local backend workspace root passed to `create_default_registry` |
| `machine_oar_sessions_root` | `str \| None = None` | Default isolated OAR sessions root passed to `create_default_registry` |
| `transportd_binary` | `str = "voltagent-transportd"` | Executable name/path for local `voltagent-transportd` bootstrap |

---

## 3. Part A: Single-Thread Persistent Agent Loop Kernel (`src/voltagent/loop/**`)

### 3.1 Checkpoint, Two-Phase `ToolEffect`, Interruption Repair, Rebuild & Compaction (`loop/checkpoint.py`)

#### Canonical Control-Plane Snapshot (`ContinuableSnapshot`) and `machine_local` Checkpoints
- Stored in `voltagent_thread_checkpoints.snapshot_payload` when `locality="control_plane"` (`host_machine_id=None`):
  - `version: int = 1`
  - `provider_family: str | None` — normalized provider family (`openai`, `anthropic`, `google`) for cross-provider switch detection.
  - `messages: list[dict[str, Any]]` — canonical message list where each entry has `{"role": "system" | "user" | "assistant", "parts": [...]}` and parts use `part_kind` in `{"text", "thinking", "tool-call", "tool-return"}` (directly compatible with `voltagent.spi.plumbing.sanitize_history_for_provider_switch`).
  - `mounted_machines: list[dict[str, str]]` — snapshot of mounted `(machine_id, alias)` pairs at last commit to detect detach/retire/replace changes across turns.
  - `interrupted_reason: str | None`, `interrupted_at: str | None`.
- Serialization/deserialization helpers (`ContinuableSnapshot.to_dict()` / `from_dict()`) validate structure and return `None` when corrupted so callers trigger `rebuild_context_from_channel`.
- `locality="machine_local"` checkpoints read and write `ThreadCheckpoint` columns (`oar_runtime`, `harness_session_id`, `host_machine_id`, `session_dir`, `last_consumed_channel_seq`, `config_hash`) directly via `repositories.save_checkpoint` / `get_latest_checkpoint` with no redundant mirror DTO.

#### Two-Phase `ToolEffect` Persistence
- `record_tool_effect_started(...)` synchronously calls `repositories.upsert_tool_effect(..., status="started")` guarded by `fencing_token` BEFORE invoking any tool.
- `record_tool_effect_finished(...)` updates the same `(thread_id, tool_call_id)` to `"completed"` or `"failed"` with `result_summary` guarded by `fencing_token` AFTER tool completion.
- On abnormal exit (tool crash, `force` cancel, `worker_draining`, worker crash), unfinished rows remain `status="started"` in PostgreSQL, preserving the honest fact that execution was dispatched without an observed outcome.

#### Interruption Repair & Machine Change Notices (`repair_interrupted_history`)
- Given a `ContinuableSnapshot`, unresolved `ToolEffect(status="started")` rows, current `ThreadMachine` mounts, and interruption metadata:
  1. Scans `snapshot.messages` for unpaired `tool-call` parts (any `tool_call_id` lacking a matching `tool-return` part) and merges any `ToolEffect(status="started")` rows.
  2. Synthesizes a provider-valid `user` message containing matching `tool-return` parts with `content={"status": "interrupted_without_observed_result", "tool_name": ..., "warning": "Side effects may already have occurred; verify current state before retrying."}` so OpenAI/Anthropic/Gemini message pairing constraints hold (`is_provider_valid`).
  3. Injects a structured `[system:recovery]` notice containing the interruption timestamp, reason, and each unresolved `call_id` / `tool_name`.
  4. Compares `snapshot.mounted_machines` against current active mounts; for any previously mounted machine that was detached, retired, or replaced, appends a `[system:machine_detached]` notice naming the affected alias/machine.
  5. Transitions repaired `started` `ToolEffect` rows to `status="interrupted"` under `fencing_token` so subsequent normal turns do not re-inject stale recovery notices.

#### `Channel Replay Projection` (`rebuild_context_from_channel`)
Implements the exact 4-step pipeline from Design 02 §2.3:
1. **Visibility-scoped fetch up to `seq = N`**: Reads the Thread's role from `voltagent_channel_members` (`member | moderator` vs `direct`). `member | moderator` fetch channel-wide `chat | action_card | system` records plus records where `from == thread:<self>` or `to == thread:<self>`; `direct` fetch strictly their own `from/to` records. If visible messages exceed `max_verbatim_messages`, keeps the newest `K` verbatim and summarizes older records via `TieredCompaction`.
2. **Role mapping & alternation normalization**: For same-thread cold rebuild (`takeover=False`), maps `from == thread:<self>` to assistant `text` parts (`@to: <to_kind>:<to_id>\n<body_text>`) and all other records to user `text` parts (`[from: <kind>:<id> | seq: <seq>]\n<body_text>`). For takeover/join (`takeover=True`), folds all historical messages into speaker-annotated user context blocks. Merges adjacent same-role messages to guarantee strict provider alternation.
3. **Honest rebuild notice**: Appends `[system:context_rebuilt]` stating context was rebuilt from Channel history up to `seq=N` and earlier raw intermediate tool outputs were omitted; if any unresolved `ToolEffect(status="started")` rows exist, includes their summary and transitions them to `interrupted`.
4. **Fenced atomic commit**: Saves the new `ThreadCheckpoint` with `fencing_token`, advances `voltagent_threads.last_consumed_channel_seq = N`, and appends a `context_rebuilt` (or caller-specified `harness_switched` / `harness_session_rebuilt`) event to `voltagent_thread_events`.

#### `TieredCompaction`
Implemented as stateless functions (`clear_tool_results`, `summarize_history`, and `TieredCompaction` orchestrator) operating over canonical message lists:
- **Tier 1 (`clear_tool_results`)**: Replaces bulky `tool-return` payloads outside the protected recent window exceeding `max_tool_result_chars` with a compact cleared stub (`{"cleared": true, "tool_name": ..., "original_chars": ...}`), strictly excluding `exclude_tools=frozenset({"reply_to", "deliver_draft"})`.
- **Tier 2 (`summarize_history`)**: Runs ONLY when context size exceeds the configured compaction threshold or on explicit `compact` control signal (never mutating history in place on normal turns, protecting Prompt Cache prefixes).
  - Normalizes delivered `reply_to(to, content)` call-plus-receipt pairs and `(held_draft -> correction -> deliver_draft)` triples into equivalent assistant `@to: <target>\n<content>` messages.
  - Retains the latest `keep_recent_messages` verbatim and summarizes older messages via an optional async summarizer callable (with a deterministic structured extractive fallback when no summarizer is configured or when LLM summarization fails).

---

### 3.2 Non-Blocking `PendingAction` Gate & In-Lease Executor (`loop/pending_actions.py`)

- **`compute_args_hash(tool_name, validated_args)`**: Canonical sorted JSON (`separators=(",", ":")`) hashed with SHA-256 (`sha256:<hex>`).
- **`PendingActionGate`** (depends directly on `MessageRouter`, not `EgressGate`, for single-transaction atomicity):
  - `request_approval(...)`:
    1. Freezes `validated_args` and computes `args_hash`.
    2. Calls `repositories.create_or_get_pending_action(...)` guarded by `fencing_token` to deduplicate active `status="pending"` rows by `(thread_id, tool_name, args_hash)`.
    3. When `created=True`, flushes a `message_kind="action_card"` message in the owning Channel via `MessageRouter.deliver(...)` carrying `{action_id, tool_name, validated_args, summary, status: "pending"}` in `metadata_json`, links `action.channel_message_id` inside the same transaction, commits, and publishes post-commit Redis notifications via `router.publish_notifications(...)`.
    4. When `created=False`, returns the existing `action_id` without emitting a duplicate `action_card`.
    5. Returns `PendingApprovalOutcome(action_id, created, yield_turn, payload={"status": "pending_approval", "action_id": ..., "tool_name": ...})`.
- **In-Lease Resolution Handlers**:
  - `execute_approved_action(...)`: Invoked strictly inside the leased Worker turn upon consuming an `InboxDelivery(delivery_kind="execute_approved_action", action_id=...)`:
    1. Loads `PendingAction` and verifies `status == "approved"`.
    2. Re-validates tool availability and policy against the turn's effective locked `tool_policies` (rejecting if policy is `"deny"`): transitions status to `"rejected_by_config_change"` via `repositories.resolve_pending_action(..., expected_token=fencing_token)`, appends `action_rejected_by_config_change` event, and returns a structured `[system:action_rejected_by_config_change]` message (`reason="tool_removed_in_new_config"`) for the next LLM step.
    3. Selects `effective_args = action.override_args if action.override_args is not None else action.validated_args` (never letting the model regenerate arguments).
    4. Records two-phase `ToolEffect` (`started` -> execute via `VoltAgentRuntimeToolExecutor` -> `completed` / `failed`), marks `PendingAction` `status="executed"` under `fencing_token`, emits `action_executed` event, and returns the execution outcome to inject into the LLM turn.
  - `handle_denied_action(...)`: Emits `action_denied` event and returns a structured `[system:action_denied]` notice for the LLM turn.

---

### 3.3 Unified Runtime Tool Surface (`loop/tools.py`)

Implements N5's `RuntimeToolExecutor` protocol (`VoltAgentRuntimeToolExecutor`) and exposes a single canonical JSON-Schema tool catalog (in MCP `{"name", "description", "inputSchema"}` shape, translated cleanly to OpenAI/Anthropic/Gemini provider tool schemas when calling `ModelGateway`), backed by PostgreSQL repositories, `EgressGate`, `PendingActionGate`, `MachineCommandDispatcher`, and `ArtifactStore`:

- **Single Normalized Policy Resolution (`build_effective_tool_policies`)**:
  - Reuses `STANDARD_RUNTIME_TOOLS` and `POLICY_GATED_RUNTIME_TOOLS` from `voltagent.transport.runtime_mcp` and builds one normalized `dict[str, ToolPolicyDecision]` at turn start into `TunnelContext.tool_policies` shared by both the built-in loop and `RuntimeMcpApp`.
  - Standard tools (`deliver_draft`, `discard_draft`, `reply_to`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`, `list_attached_machines`, `machine_keep_awake`, `create_snapshot`, `request_user_approval`) default to `"allow"` unless overridden in `runtime_config["tool_policies"]` (disabling a tool is expressed uniformly as `"deny"`).
  - Policy-gated tools (`create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `update_channel_members`, `send_to_channel`) default to `"deny"` (fail-closed) unless explicitly set to `"allow"` or `"require_approval"`.
  - Workspace tools share one 4-handler implementation and expose a single name set per harness context: `machine_{exec,files_list,files_read,files_write}` in the built-in loop when 1+ machines are mounted; `remote_machine_{exec,files_list,files_read,files_write}` in OAR `/mcp/runtime` only when 2+ machines are mounted (Design 06 §2.2).
  - Honors `runtime_config.get("yield_turn_on_pending")` (global bool or per-tool mapping) for `"require_approval"` decisions.
- **Standard Tools**:
  - `deliver_draft(draft_id, to)` and `discard_draft(draft_id)` -> `EgressGate.deliver_draft` / `discard_draft`.
  - `reply_to(to, content, attachments?)` -> `EgressGate.reply_to` (enforcing cross-channel `external_sender` + atomic outbound mirror).
  - `list_channel_members()` -> `repositories.list_channel_members` on owning `channel_id`.
  - `read_channel_messages(after_seq?, limit?)` -> visibility-filtered read on owning `channel_id` (enforcing `member|moderator` vs `direct` isolation).
  - `search_channel_messages(query, limit?)` -> `repositories.search_channel_messages` hard-scoped to `[thread.channel_id]` and visible `message_kinds`, post-filtered for visibility.
  - `list_attached_machines()` -> active `ThreadMachine` mounts joined with logical `Machine` rows.
  - `machine_keep_awake(duration_seconds, machine?)` -> resolves mounted machine by alias (or default/sole mount), clamps to `max_keep_awake_seconds`, calls `MachineCommandDispatcher.keep_awake`, updates `voltagent_machines.awake_until`.
  - `create_snapshot(machine?, labels?)` -> resolves mounted machine, calls `MachineCommandDispatcher.create_snapshot`.
  - `request_user_approval(summary, payload?)` -> persists a non-blocking `PendingAction` + `action_card` via `PendingActionGate`.
- **Policy-Gated Tools**:
  - `create_machine(backend_type?, snapshot_ref?, alias?, access_mode?)` -> provisions a new logical Machine strictly in `ctx.resource_group_id` with `allow_cross_group_mount=False` forced; persists via `repositories.create_machine` and mounts onto `ctx.thread_id` if `alias` is supplied (compensating destroy on DB failure).
  - `attach_machine(machine_id, alias, permissions?)` -> `repositories.mount_machine` (enforcing same-RG / `allow_cross_group_mount` + same-namespace checks).
  - `detach_machine(machine_id)` -> `repositories.unmount_machine`.
  - `retire_machine(machine_id)` -> enforces `machine.resource_group_id == ctx.resource_group_id` (refusing to retire cross-group borrowed machines with `ForbiddenError`), retires via `repositories.retire_machine`, and best-effort dispatches physical destroy.
  - `update_channel_members(action, actor_kind, actor_id, role?)` -> updates membership strictly on the Thread's owning `channel_id`.
  - `send_to_channel(channel_id, content, attachments?)` -> routes via `EgressGate.reply_to(..., to_kind="channel", to_id=channel_id)` enforcing `external_sender` + same namespace + atomic outbound mirror.
- **Machine Workspace Tools** (`machine_exec`, `machine_files_list`, `machine_files_read`, `machine_files_write` / OAR peer `remote_machine_*`):
  - Backed by `MachineCommandDispatcher`, resolving target by `alias` (defaulting to the Thread's `is_default` or sole mount).
  - Mount permission enforcement: `ro` mounts permit `list` and `read` only, rejecting `write` and `exec` with `{"error": "permission_denied", "reason": "read_only_mount"}`.
  - Honest `MachineLostError` handling: catches `MachineLostError` (or `GatewayHTTPError(code="machine_lost")`), records a `machine_lost` telemetry event + `ThreadEvent`, and returns a structured `{"error": "machine_lost", "machine_id": ..., "alias": ..., "message": ...}` notice without silently recreating an empty machine.

---

### 3.4 Dual-Harness Turn Engine (`loop/runner.py`, `loop/oar_driver.py`)

#### `ThreadLoopRunner` (`loop/runner.py`)
Executes a single leased wakeup for a `Thread` holding `(thread_id, fencing_token)`:

1. **Control & Inbox Ingestion**:
   - Consumes pending `ControlSignal`s (`cancel`, `compact`, `rebuild_context`, `revocation_check`).
   - If a `cancel` signal is already pending before turn start, handles it cleanly and exits without invoking the LLM.
2. **Admission & Intra-Turn Config Lock**:
   - Calls `AdmissionGuard.check(AdmissionRequest(resource_group_id, thread_id, namespace, profile_id, last_config_hash, purpose, inline_runtime_config))`.
   - `denied`: appends `admission_denied` `ThreadEvent`, drops all pending `InboxDelivery` rows via `repositories.drop_pending_deliveries(..., drop_reason="admission_denied")`, appends `input_dropped` `ThreadEvent` for each dropped delivery, clears cached ephemeral credentials, releases lease to `idle` (`has_pending_work=False`).
   - `transient_error`: increments per-thread failure attempt counter, schedules `next_wake_at = now + backoff_seconds`, preserves `has_pending_work=True`, releases lease back to prior non-running status (`idle` or `interrupted`).
   - `admitted`: locks `(config_hash, runtime_config, ephemeral_credentials)` for the entire turn and computes `effective_tool_policies` once. If `thread.last_config_hash != config_hash`, updates `last_config_hash` and appends `config_changed(from_hash, to_hash)` event.
3. **Checkpoint Load, Rebuild, Interruption Repair & Provider Sanitization**:
   - Determines target `harness_type` (`"pydantic_ai"` or `"oar"`) from `thread.harness_config` / `runtime_config`.
   - Loads latest `ThreadCheckpoint`. Triggers `rebuild_context_from_channel` if:
     - `rebuild_context` control signal was received;
     - latest checkpoint is `invalidated` or corrupted;
     - `harness_type` changed from the checkpoint's `harness_type` (records `harness_switched`);
     - `oar` checkpoint's `host_machine_id` was detached/retired/changed (records `harness_session_rebuilt`).
   - If `thread_prior_status == "interrupted"` on a `control_plane` checkpoint, runs `repair_interrupted_history` and transitions repaired `started` `ToolEffect` rows to `"interrupted"`.
   - Compares checkpoint `provider_family` against locked `runtime_config` provider family; on mismatch, runs `sanitize_history_for_provider_switch`.
   - If `compact` control signal was received, runs `TieredCompaction` and persists a compacted checkpoint (if no inbox deliveries remain, releases lease to `idle` without an extra LLM turn).
4. **In-Lease `PendingAction` Execution & Unread Channel Catch-Up**:
   - Consumes pending `InboxDelivery` rows ordered by `priority DESC, created_at ASC`.
   - Executes `execute_approved_action` and processes `action_denied` items first via `pending_actions.py`, producing structured inbound messages.
   - Catches up any unread visible `ChannelMessage`s with `seq > thread.last_consumed_channel_seq` (excluding messages already rendered from consumed deliveries) and formats each inbound message with `[from: <kind>:<id> | channel: <id> | seq: <seq>]` (plus low-budget hint if present in metadata).
   - Appends `turn_started` event via `EgressGate.emit_execution_step`.
5. **Control Listener & Dual-Mode Cancel / Steer**:
   - Subscribes to `thread_control_key(thread_id)` for the turn's lifetime (with DB fallback check at every step boundary) to observe:
     - `cancel(mode="cooperative")`: stops new tool admissions, aborts active LLM text stream immediately or waits up to `cooperative_cancel_grace_seconds` for the active tool call to finish cleanly, persists `complete` checkpoint if clean, emits `cancelled(mode="cooperative")`, returns to `idle`. If grace expires, degrades automatically to `force`.
     - `cancel(mode="force")` or external `worker_draining` event: cancels the turn task immediately, aborts upstream LLM stream / OAR runner, destroys only this Thread's tunnel, calls `EgressGate.abort_turn`, preserves unfinished `ToolEffect(status="started")`, saves `interrupted` checkpoint, drops remaining unconsumed pending deliveries with `input_dropped(reason=...)` on `force` cancel (preserving pending work on `worker_draining` for rapid takeover), appends `cancelled(mode="force")` / `worker_draining` event, releases lease to `interrupted`.
     - `steer` (`when="now"`) / `interrupt` (`when="interrupt"`): wakes step-boundary inbox drain; `interrupt` aborts an active LLM text stream (discarding uncommitted draft text while preserving committed `reply_to` outputs) and immediately merges the new input into the next model step.
     - `revocation_check`: re-runs `AdmissionGuard.check(..., purpose="renew")` at the next boundary; on `denied`, immediately aborts the turn cleanly.
6. **`pydantic_ai` Execution Loop**:
   - Runs a bounded multi-step loop enforcing `request_limit` (default 20), wall-clock `turn_timeout_seconds` (default 300s), and repeated-tool loop detection (`max_identical_tool_repeats`, default 3 -> injects warning or stops cleanly with `loop_detected`).
   - Streams model output through `StreamingModelGateway.stream(...)` (or `ModelGateway.invoke(...)` fallback) with `TurnStreamFilter` configured from `thread.addressing_mode` and `is_implicit_default_eligible(...)`.
   - Coalesces authorized text deltas (flushing by interval/size window) and emits via `EgressGate.emit_text_delta`; emits `thinking_delta` as ephemeral thread events without entering the chat channel.
   - Executes returned tool calls sequentially with two-phase `ToolEffect`, normalized `tool_policies` checks, `PendingActionGate` (honoring `yield_turn_on_pending`), `EgressGate.emit_execution_step`, and intermediate `ContinuableSnapshot` persistence.
   - On final text without tool calls:
     - `STREAMING_AUTHORIZED`: commits via `EgressGate.commit_chat_message`.
     - `SILENT_SUPPRESS`: finishes without posting to Channel.
     - `VIOLATION_HOLD`: stages draft via `EgressGate.stage_draft` and executes up to `max_egress_retries` (default 2) private recovery rounds exposing `deliver_draft` / `discard_draft`; if still non-compliant, emits `turn_failed(reason="egress_protocol_violation")`.
   - Persists final `complete` checkpoint + advances `last_consumed_channel_seq`, triggers `TieredCompaction` if over threshold, records sanitized usage to `TelemetrySink`, emits `turn_ended` + `ActorCallbackSink.emit` (when configured), and releases lease to `idle` (setting `has_pending_work` based on remaining `after_turn` / `when_idle` / newly arrived pending deliveries).

#### `OarTurnDriver` (`loop/oar_driver.py`)
- Owns a single Worker-scoped `TransportRouter` (holding one shared instance each of `LlmProxyApp`, `RuntimeMcpApp(executor=VoltAgentRuntimeToolExecutor(...))`, `ExternalMcpProxyApp`, `ArtifactsProxyApp`, and optional `integration.host_asgi_app`) to preserve HTTP connection pooling across turns and close proxy pools cleanly once via `aclose()` during `WorkerRuntime.stop()`.
- Per OAR turn:
  - Verifies an active mounted `is_execution_host=True` `permissions="rw"` Machine on `thread_id`.
  - Acquires `ControlEndpoint` via `MachineBackend.get_control_endpoint(handle)` (handling `MachineLostError` honestly by invalidating the `machine_local` checkpoint and emitting `machine_lost`).
  - Opens `TransportdControlClient(endpoint)` and calls `create_tunnel(thread_id=..., machine_id=...)`.
  - Starts a per-turn `ReverseH2TunnelClient` binding the shared `TransportRouter` with the turn-scoped `TunnelContext`.
  - Opens or resumes the OAR session via `create_oar_session(thread_id, tunnel_id, oar_runtime, harness_session_id, cwd, env)` injecting loopback `/llm/*` and `/mcp/runtime` URLs.
  - Sends `oar_prompt(...)` (including rebuilt replay context when newly opened/rebuilt).
  - Runs concurrent control handling (`oar_steer`, `oar_compact`, `oar_abort`) while consuming `stream_oar_events(...)`:
    - Maps OAR text deltas through `TurnStreamFilter` -> `EgressGate.emit_text_delta`.
    - Maps OAR tool/milestone records to `EgressGate.emit_execution_step` (and coarse-grained `ToolEffect` entries for local OAR tool calls).
    - Commits final authorized response via `EgressGate.commit_chat_message`.
  - Persists `locality="machine_local"` `ThreadCheckpoint` columns directly (`oar_runtime`, `harness_session_id`, `host_machine_id`, `session_dir`, `last_consumed_channel_seq`, `config_hash`).
  - In `finally`: ALWAYS closes `ReverseH2TunnelClient`, calls `runtime_mcp_app.clear_tunnel_sessions(tunnel_id)`, calls `delete_tunnel(tunnel_id)` (affecting ONLY this Thread's tunnel), closes `TransportdControlClient`, and releases in-memory credentials.

---

## 4. Part B: Multi-Replica Worker Pool, Maintenance & Direct Machine RPC (`src/voltagent/worker/**`)

### 4.1 `LocalMachineCommandDispatcher` & `MachineRpcWorker` (`worker/machine_rpc.py`)
- **`LocalMachineCommandDispatcher`** implements `voltagent.gateway.machine_dispatch.MachineCommandDispatcher` directly over `MachineBackendRegistry`, `KeepAwakeManager`, `PortableSnapshotBackend`, `TransportdControlClient`, and `ArtifactStore`:
  - Supports all 11 `MachineRpcMethod` operations: `create_machine`, `exec_machine`, `list_files`, `read_file`, `write_file`, `upload_file`, `download_file`, `keep_awake`, `create_snapshot`, `delete_snapshot`, `retire_machine`.
  - Maps domain errors to structured `GatewayHTTPError`: `MachineLostError -> 410 machine_lost`, `MachineUnavailableError -> 503 machine_unavailable`, `MachineConfigError -> 400 machine_config_error`, `SnapshotError(code="snapshot_not_found") -> 404`, `TransportdError -> status_code`.
  - File operations use `TransportdControlClient` when the backend exposes a `ControlEndpoint` (`transport_dial_mode != "none"`), with a safe path-contained local workspace fallback (`resolve().is_relative_to(workspace_dir)`, rejecting traversal/symlinks) when operating on a `local` machine without a transportd endpoint.
  - Snapshot deletion removes local blob files on `LocalFsArtifactStore` (and returns honest metadata for backends without per-object delete).
- **`MachineRpcWorker`**:
  - Background loop consuming `MACHINE_RPC_REQUEST_QUEUE` (`"voltagent:machine_rpc:requests"`) via `BLPOP` (zero inbound TCP ports).
  - Bounds concurrent dispatches with `asyncio.Semaphore(max_concurrency)` (defaulting to `settings.worker_concurrency`).
  - Translates wire base64 payloads (`upload_file`: `content_b64 -> bytes`; `download_file`: `bytes -> content_b64`) cleanly to match `RedisMachineCommandDispatcher`.
  - Pushes `MachineRpcResponse.to_json()` via `RPUSH` to `machine_rpc_reply_key(request_id)` and sets `EXPIRE 60`.

### 4.2 Multi-Replica Claim Pool (`worker/pool.py`)
- **`WorkerPool`**:
  - Subscribes to Redis `WAKE_CHANNEL` (auto-reconnecting on error) to wake immediately when Gateway enqueues work, backed by a periodic `poll_interval_seconds` (default `1.5s`) DB fallback sweep.
  - Claims up to `concurrency - active_count` pending Threads atomically via `repositories.claim_pending_threads` (`FOR UPDATE SKIP LOCKED`, incrementing `fencing_token`).
  - Runs a per-lease heartbeat coroutine every `lease_ttl_seconds / 3` calling `repositories.renew_lease`; on `FencingError`, cancels the Thread's active turn task immediately.
  - Updates `VoltAgentMetrics.set_worker_active_leases(...)` on every lease acquisition/release.
  - Writes an atomic ISO-8601 timestamp heartbeat to `worker_health_file` (when configured) on every claim-loop tick so production Docker `HEALTHCHECK` can verify Worker health with zero inbound listening ports.
  - Graceful `drain()` on `SIGTERM`/`SIGINT`: stops claiming new work immediately, waits up to `drain_grace_seconds` for active turns to finish naturally, then signals `worker_draining` to any remaining active turns so they checkpoint `interrupted`, preserve pending work, and release leases for rapid takeover.

### 4.3 Leader-Elected Maintenance Scheduler (`worker/maintenance.py`)
- **`LeaderMaintenanceRunner`**:
  - Uses a dedicated PostgreSQL connection executing `SELECT pg_try_advisory_lock(:lock_id)` with a fixed 64-bit VoltAgent maintenance lock key to elect exactly one active leader across all Worker replicas (releasing cleanly via `pg_advisory_unlock` on shutdown, or automatically on process crash).
  - Exposes both a background loop and deterministic single-pass methods for direct testing:
    1. **Lease Reaper (`run_lease_reaper_once`)**: calls `repositories.reap_expired_leases(..., requeue=...)`, commits, and publishes wake nudges for requeued Threads.
    2. **Stage 2/3 Machine & Tombstone GC (`run_machine_and_tombstone_gc_once`)**:
       - Stage 2: scans `repositories.list_machines_due_for_gc(...)`, cancels any local keep-awake lease, calls `backend.destroy(handle)` idempotently, and marks `destroyed` via `repositories.mark_machine_destroyed(...)` (or schedules exponential backoff via `repositories.record_machine_gc_failure(...)` on failure).
       - Stage 3: scans unpurged `Tombstone` rows (`purged_at IS NULL`); destroys any remaining non-destroyed Machines in scope first (retaining the tombstone unpurged if any physical destroy fails transiently), calls `artifact_store.purge_scope(...)`, and executes `repositories.purge_tombstoned_scope(...)`.
    3. **Generalized Worker Idle Stopper (`run_idle_stopper_once`)**:
       - Selects registered backends with `sleep_behavior == "ephemeral"` and `native_idle_ttl is False` (`docker`, `openshell`, `agent-sandbox`, or matching custom backends).
       - Queries `repositories.list_idle_machines_for_stop(...)` using `now - machine_idle_stop_ttl_seconds`.
       - Tracks `(machine_id -> stopped_last_used_at)` in memory to avoid repeatedly stopping an already-stopped machine until `last_used_at` advances.
       - Calls `backend.stop_idle(handle)` while keeping logical `voltagent_machines.status == "active"`; records `metrics.inc_machine_idle_stop(...)` on stop and `metrics.inc_machine_lost(...)` on `MachineLostError`.
    4. **Queue Depth Gauge**: updates `metrics.set_pending_work_queue_depth(...)` from `COUNT(*) WHERE has_pending_work = true`.

---

## 5. Part C: Complete Production `app.py` (`src/voltagent/app.py`)

Unifies shared infrastructure ownership across all 3 runtime modes via a single internal `_RuntimeInfra` bundle (initializing and closing `Database`, `RedisClient`, `IntegrationAdapter`, and a single `VoltAgentMetrics` instance reusing `getattr(integration.telemetry, "metrics", None) or VoltAgentMetrics()` so `/metrics` and `OtelTelemetrySink` share one `CollectorRegistry`):

- **`WorkerRuntime` + `create_worker_runtime(settings, ...)` + `run_worker(settings)`**:
  - `WorkerRuntime` owns strictly worker-side components (`MachineBackendRegistry`, `KeepAwakeManager`, `PortableSnapshotBackend`, shared `TransportRouter` proxies, `LocalMachineCommandDispatcher`, `MessageRouter`, `EgressGate`, `ThreadLoopRunner`, `WorkerPool`, `LeaderMaintenanceRunner`, and optional `MachineRpcWorker`) with clean `start()` / `stop()` lifecycle (no `owns_infra` toggle).
  - `create_worker_runtime(...)` builds `WorkerRuntime` against a caller-supplied or newly created `_RuntimeInfra`; `run_worker(settings)` manages `_RuntimeInfra` + `WorkerRuntime(enable_machine_rpc=True)` with `SIGTERM`/`SIGINT` handlers for graceful drain and **zero inbound TCP ports** (`uvicorn` is NEVER imported or started in `MODE=worker`).
- **`create_app(settings)`**:
  - Rejects `mode == "worker"` with `ValueError` so HTTP servers are never accidentally bound in Worker mode.
  - **`VOLTAGENT_MODE=gateway`**: Uses `_RuntimeInfra`, wires `RedisMachineCommandDispatcher(redis)` into `GatewayDependencies`, and registers HTTP `/v3/*` + `WS /v3/stream` via `register_gateway(app, deps)`. Lifespan shutdown closes all active WS clients with `1001 going_away` via `stream_registry.close_all_going_away()`, then closes `_RuntimeInfra`.
  - **`VOLTAGENT_MODE=all`**: Uses `_RuntimeInfra`, creates an in-process `WorkerRuntime(enable_machine_rpc=False)` (Gateway dispatches directly to `worker_runtime.machine_dispatcher` without an idle Redis `BLPOP` loop), and registers all Gateway routes. Lifespan starts `WorkerRuntime` on startup and shuts down WS (`1001 going_away`) -> `WorkerRuntime.stop()` -> `_RuntimeInfra.aclose()` on shutdown.
- **`main()`**:
  - Reads `VoltAgentSettings()`. If `settings.mode == "worker"`, runs `asyncio.run(run_worker(settings))` (zero listening ports). Otherwise runs `uvicorn.run(create_app(settings), host=settings.host, port=settings.port)`.
