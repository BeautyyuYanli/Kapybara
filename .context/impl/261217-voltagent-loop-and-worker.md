# VoltAgent Loop Kernel, Worker Pool & Multi-Mode Runtime (`voltagent-loop-and-worker`)

## 1. Interfaces and Contracts

### Process Entrypoints & Configuration (`VOLTAGENT_*`)

- **CLI entrypoint**: `voltagent-server` (`voltagent.app:main`) dispatches by `VOLTAGENT_MODE` (`"gateway" | "worker" | "all"`, default `"all"`):
  - `VOLTAGENT_MODE=gateway`: serves the FastAPI Gateway (HTTP + WebSocket + Prometheus `/metrics`) over `VOLTAGENT_HOST:VOLTAGENT_PORT` and forwards all Machine operations to Workers over Redis (`RedisMachineCommandDispatcher`).
  - `VOLTAGENT_MODE=worker`: executes `run_worker()` directly without importing `uvicorn` or binding any inbound TCP ports, serving Thread turns, Leader maintenance, and the Redis `BLPOP` Machine RPC consumer.
  - `VOLTAGENT_MODE=all`: serves the FastAPI Gateway with an in-process `WorkerRuntime` (`enable_machine_rpc=False`, using `LocalMachineCommandDispatcher` directly in memory).
- **Programmatic factories**:
  - `create_app(settings=None, *, database=None, redis=None, integration=None, registry=None) -> FastAPI`: supports `"gateway"` and `"all"` modes; raises `ValueError` if `settings.mode == "worker"`. Populates `app.state.{settings, integration, metrics, worker_runtime, stream_registry}`.
  - `create_worker_runtime(settings=None, *, infra=None, database=None, redis=None, integration=None, metrics=None, registry=None, enable_machine_rpc=True) -> WorkerRuntime` and `run_worker(settings=None, *, stop_event=None, database=None, redis=None, integration=None, registry=None, install_signal_handlers=True) -> None`.
  - Caller-injected `database`, `redis`, and `integration` instances are never closed by `run_worker()`, `create_app()`, or `WorkerRuntime.stop()`; internally constructed infrastructure is owned and closed automatically on shutdown.
- **Additive `VoltAgentSettings` fields (`VOLTAGENT_*` env vars; all existing fields preserved)**:
  - `VOLTAGENT_WORKER_ID` (`str | None`, auto-generated when unset)
  - `VOLTAGENT_WORKER_CONCURRENCY` (`int`, default `8`, `>= 1`)
  - `VOLTAGENT_WORKER_POLL_INTERVAL_SECONDS` (`float`, default `1.5`, `> 0`)
  - `VOLTAGENT_WORKER_DRAIN_GRACE_SECONDS` (`float`, default `30.0`, `>= 0`)
  - `VOLTAGENT_WORKER_HEALTH_FILE` (`str | None`, default `None`)
  - `VOLTAGENT_WORKER_REQUEUE_REAPED_THREADS` (`bool`, default `True`)
  - `VOLTAGENT_MACHINE_IDLE_STOP_TTL_SECONDS` (`int`, default `900`, `>= 1`)
  - `VOLTAGENT_MAX_KEEP_AWAKE_SECONDS` (`int`, default `3600`, `>= 1`)
  - `VOLTAGENT_MACHINE_LOCAL_ROOT` (`str | None`, default `None`)
  - `VOLTAGENT_MACHINE_OAR_SESSIONS_ROOT` (`str | None`, default `None`)
  - `VOLTAGENT_TRANSPORTD_BINARY` (`str`, default `"voltagent-transportd"`)

### Agent-Facing Runtime Tools & Policy Gate

- `VoltAgentRuntimeToolExecutor` implements `RuntimeToolExecutor` for both the built-in `pydantic_ai` harness and OAR's Reverse-H2 `/mcp/runtime` endpoint:
  - **Standard tools**: `deliver_draft`, `discard_draft`, `reply_to`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`, `list_attached_machines`, `machine_keep_awake`, `create_snapshot`, `request_user_approval`, plus `upload_artifact` / `download_artifact` when an `ArtifactStore` is configured.
  - **Policy-gated tools** (default `"require_approval"`, fail-closed on `"deny"`): `create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `update_channel_members`, `send_to_channel`.
  - **Mounted Machine workspace tools**: `machine_exec`, `machine_files_list`, `machine_files_read`, `machine_files_write` in the built-in harness when `>= 1` Machine is mounted; `remote_machine_*` in OAR `/mcp/runtime` only when `>= 2` Machines are mounted.
- **Security & permission invariants**:
  - `ro` mounts reject `*_exec` and `*_files_write` with a structured error.
  - `create_machine` always forces `allow_cross_group_mount=False` and runs compensating `retire_machine` if PostgreSQL persistence fails.
  - `retire_machine` enforces same-`ResourceGroup` ownership.
  - `read_channel_messages` and `search_channel_messages` enforce `member | moderator` vs `direct` visibility isolation (`direct` Threads cannot read messages addressed to other recipients).
  - `MachineLostError` from workspace or OAR operations is never silently hidden: it emits a `machine_lost` `ThreadEvent`, increments `voltagent_machine_lost_total`, invalidates affected `machine_local` checkpoints on OAR host loss, and returns a structured `machine_lost` error payload to the model.
- **Non-blocking `PendingAction` Gate**:
  - Policy `"require_approval"` (and `request_user_approval`) freezes `validated_args`, deduplicates by `(thread_id, tool_name, args_hash)`, persists `PendingAction` and a `message_kind="action_card"` `ChannelMessage` without waking peer Threads or consuming `auto_wake_credits`, and returns `{"status": "pending_approval", "action_id": ...}` (honoring `yield_turn_on_pending`).
  - On `action_approved`, the Worker re-evaluates effective turn `tool_policies` (marking `rejected_by_config_change` if disabled), executes frozen `validated_args` or explicit `override_args` inside a two-phase `ToolEffect`, transitions `PendingAction.status` to `"executed"` even if tool execution raises (recording `ToolEffect.status="failed"` to prevent duplicate destructive re-runs), and handles `request_user_approval` as a non-recursive confirmation.

### Direct Machine RPC (`MachineCommandDispatcher` & `MachineRpcWorker`)

- `LocalMachineCommandDispatcher` implements all 11 `MachineRpcMethod` operations (`create_machine`, `exec_machine`, `list_files`, `read_file`, `write_file`, `upload_file`, `download_file`, `keep_awake`, `create_snapshot`, `delete_snapshot`, `retire_machine`), translating domain errors to HTTP status codes (`NotFoundError -> 404`, `ConflictError -> 409`, `PermissionDeniedError -> 403`, `MachineConfigError -> 400`, `MachineLostError -> 410`, `MachineUnavailableError -> 503`, `SnapshotError -> 502`, missing snapshot backend `-> 501`).
- `create_machine` pre-allocates `machine_id`, runs compensating `backend.destroy` if snapshot restore fails, and returns `"machine_id"` alongside backend metadata. `keep_awake` delegates TTL clamping (`max_keep_awake_seconds`) and renewal tracking to `KeepAwakeManager` and cancels leases cleanly on `duration_seconds=0` or `retire_machine`.
- `MachineRpcWorker` consumes `voltagent:machine_rpc:requests` via Redis `BLPOP` only after acquiring an `asyncio.Semaphore(max_concurrency)` permit (preventing saturated replicas from hoarding work), maps malformed payloads to `400`, and pushes `MachineRpcResponse` to `voltagent:machine_rpc:reply:{request_id}` with `EXPIRE 60`.

## 2. Data Models and Storage Invariants

- **Checkpoints (`ThreadCheckpoint`)**:
  - Control-plane checkpoints (`locality="control_plane"`, `harness_type="pydantic_ai"`) store strictly validated `ContinuableSnapshot` JSON payloads (`version`, `provider_family`, normalized message/part history, and mounted-machine metadata). Malformed payloads fail validation and trigger `Channel Replay Projection`.
  - OAR checkpoints (`locality="machine_local"`) store `oar_runtime`, `host_machine_id`, `harness_session_id`, and `session_dir` with `snapshot_payload=None`. Loss/retirement of `host_machine_id` or an idle `rebuild_context` marks the checkpoint `state="invalidated"` (`host_machine_id=None`, `harness_session_id=None`) so the next active OAR turn seeds a fresh session from visible Channel history.
- **Two-phase `ToolEffect` ledger**:
  - Every side-effecting tool invocation—in the built-in loop, approved `PendingAction` execution, and OAR `/mcp/runtime` `tools/call`—commits `ToolEffect(status="started")` before executing the handler and updates to `"completed"` or `"failed"` afterward.
  - Abnormal interruption leaves `status="started"` rows intact; recovery detects them from PostgreSQL, transitions them to `"interrupted"`, and injects synthetic `interrupted_without_observed_result` tool returns and `[system:recovery]` / `[system:context_rebuilt]` notices (including `repaired_effect_ids` on rebuild events).
- **Lock ordering & watermark monotonicity**:
  - `PendingActionGate.request_approval` locks `Channel` `FOR UPDATE` before locking/writing `Thread`-scoped `PendingAction` rows, preserving strict `Channel -> Thread` lock order.
  - `Thread.last_consumed_channel_seq` advances only across consumed inbound deliveries and visible catch-up messages strictly below any pending deferred (`when_idle` / mid-turn `after_turn`) delivery; committing a Thread's own outbound chat reply does not advance `last_consumed_channel_seq`, preventing concurrent non-mention channel messages from being skipped.
  - Active context rebuilds exclude pending inbound and deferred message IDs (`exclude_message_ids`) so triggering messages are injected exactly once and deferred deliveries never leak prematurely.

## 3. Lifecycles

- **Thread Turn State Machine (`idle | running | interrupted | archived`)**:
  - `WorkerPool` claims pending Threads via PostgreSQL `FOR UPDATE SKIP LOCKED`, maintaining leases via `lease_ttl_seconds / 3` heartbeats and cancelling local execution immediately upon `FencingError`.
  - Turn start runs `AdmissionGuard.check`: permanent denial emits `admission_denied`, drops pending inputs (`input_dropped`), and returns to `idle`; transient failure schedules exponential backoff via `next_wake_at`.
  - Intra-turn `runtime_config` is frozen for the turn; cross-turn config hash changes emit `config_changed(from_hash, to_hash)` and cross-provider switches sanitize vendor-opaque history fields before persistence and invocation.
  - Built-in loop enforces `request_limit`, wall-clock turn timeout, repeated-tool loop detection, `TieredCompaction` (Tier 1 preserving `reply_to`/`deliver_draft`; Tier 2 folding delivered egress pairs only on compaction), and `TurnStreamFilter` -> `EgressGate` (`VIOLATION_HOLD` stages drafts for private `deliver_draft` recovery).
- **OAR Harness Turn & Tunnel Lifecycle**:
  - Each OAR turn verifies an `is_execution_host` `rw` mounted Machine, allocates a per-Thread `TransportTunnel` and `ReverseH2TunnelClient` backed by one Worker-scoped `TransportRouter` (preserving HTTP proxy pools and closing them on `WorkerRuntime.stop()`), starts or resumes the OAR session via `voltagent-transportd`, streams SSE events through `TurnStreamFilter` -> `EgressGate`, and destroys only that Thread's tunnel and MCP sessions in `finally`.
  - Standalone OAR `compact` awaits completion events on the OAR SSE stream before emitting `context_compacted` and tearing down the session when `supports_compact=True`, and returns cleanly without invoking `oar_prompt` when `supports_compact=False`.
  - Mid-turn `steer` consumes pending `when="now"` `InboxDelivery` rows before invoking `oar_steer` (unless `supports_mid_turn_steer=False`, which leaves deliveries pending); `interrupt`, runner crashes (`exit_code != 0` or `signal`), revocation, drain, and cancel abort via `egress_gate.abort_turn` without committing partial text.
- **Multi-Replica Worker Pool & Leader Maintenance**:
  - `WorkerPool` combines Redis `WAKE_CHANNEL` push wakeups with a periodic PostgreSQL sweep, writes atomic UTC heartbeats to `VOLTAGENT_WORKER_HEALTH_FILE` when configured, and on `SIGTERM`/`SIGINT` enters graceful drain (`worker_drain_grace_seconds`) before interrupting remaining turns so peers can recover them.
  - `LeaderMaintenanceRunner` coordinates single-leader maintenance via a session-scoped PostgreSQL Advisory Lock (probing `pg_locks` live to detect dropped leader connections and avoid split-brain), executing Lease Reaper, Stage 2/3 Machine and Tombstone GC with exponential retry backoff, Generalized Worker Idle Stopper, and pending-work queue depth metrics.

## 4. Externally Observable Behavior

- **Live WebSocket & Redis Event Streams**:
  - Execution step milestones (`turn_started`, `model_response`, `tool_call`, `tool_result`, `context_compacted`, `loop_detected`, `action_denied`, `machine_lost`, `turn_failed`) are published exactly once per committed event (no duplicate `execution_step` frames on channel or resource-group streams).
  - Tool invocations and mid-stream interrupts emit `draft_reset` before subsequent streaming; aborted turns emit `turn_aborted`.
  - Gateway shutdown closes active WebSocket streams with `1001 going_away`.
- **Dual-Mode Cancel & Delivery Semantics**:
  - `cancel(mode="cooperative")` allows clean stop (degrading to `force` after grace timeout), sets `Thread.status="idle"`, and preserves queued `after_turn` deliveries (`has_pending_work=True`); `cancel(mode="force")` cancels active tasks immediately, aborts OAR sessions, persists `interrupted` state, and drops pending deliveries with `input_dropped`.
  - `when="after_turn"` deliveries are deferred until the active turn ends; `when="when_idle"` deliveries are deferred behind higher-priority deliveries and delivered once after immediate work drains.
  - Harness switches (`oar <-> pydantic_ai` or `oar_runtime` changes) emit `harness_switched` and transition checkpoint locality (`machine_local` <-> `control_plane`) via 4-step `Channel Replay Projection`.
- **Observability**:
  - `Gateway` and `WorkerRuntime` share a single `VoltAgentMetrics` registry (`integration.telemetry.metrics` when provided), exposing `voltagent_worker_active_leases`, `voltagent_pending_work_queue_depth`, `voltagent_machine_idle_stops_total`, and `voltagent_machine_lost_total`.
