# Kaly Runtime Design 02: Single-Thread Persistent Agent Loop Kernel

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-2 / LD-3 / LD-5 / LD-6 / LD-7 / LD-9 / LD-12**)

---

## 1. Responsibilities and Minimal 4-State Machine

Kaly's Agent Loop runs inside the `kaly-worker` process pool on **`pydantic-ai`**, orchestrated by a **Thread Runtime control shell** that manages single-writer leases, integrated `Switchboard` inbox consumption and reply commits, faithful trajectory recording, `control_plane` checkpoints, non-blocking waits, on-demand Tier-1 OpenSOL `Machine` mounting, and turn-boundary config updates.

### 1.1 `Thread` (Stable Logical Identity & Faithful Trajectory) vs. `Checkpoint` (Disposable Working Memory)

| Layer | Backing Storage | Stability and Mutation Semantics |
| --- | --- | --- |
| **`Thread`** *(Stable Logical Identity & Integrated Switchboard Mailbox)* | `kaly_threads`, `kaly_switchboard_sources`, `kaly_switchboard_inbox`, `kaly_thread_machines`, `kaly_tool_effects`, `kaly_outbound_deliveries`, and monotonic **`kaly_thread_events`** | `thread_id` remains stable across dynamic `source_id` bindings, `Machine` mounts/unmounts, turn-boundary config/model changes, compaction, and context resets. |
| **`Checkpoint`** *(Disposable `control_plane` Working Memory)* | `kaly_thread_checkpoints` in PostgreSQL (`pydantic-ai` serialized message history + metadata) | **Persisted within a turn** alongside `kaly_tool_effects` to guarantee crash recovery without replaying side effects. **Across turns, treated as disposable working memory**: on cold GC or `POST /v3/threads/{id}/reset-context`, re-initialized cleanly via lightweight conversation summary from `kaly_thread_events` (**LD-9**). |

### 1.2 Minimal 4-State Machine (LD-2)

Per **LD-2**, `CallDeferred`, `ApprovalRequired`, `waiting_deferred`, and blocking tool-approval ledgers do not exist. A `Thread` has strictly 4 orthogonal states:

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> running : "Switchboard wake (high / normal / explicit poll) + acquire lease"
    running --> idle : "pending queue drained (or cooperative cancel)"
    running --> interrupted : "force cancel / worker crash / lease expired / worker draining"
    interrupted --> running : "resume (repair dangling tool calls + inject recovery notice)"
    idle --> archived : "resource_group retire / thread archive / tombstone"
    interrupted --> archived : "resource_group retire / thread archive / tombstone"
```

---

## 2. Faithful Trajectory Ledger, Two-Phase `ToolEffect`, and Lightweight Context Reset

### 2.1 Faithful Trajectory Recording (`kaly_thread_events`) & `ToolEffect`

Every state mutation inside a `Thread` run is guarded by `fencing_token`, and **`kaly_thread_events`** persists the complete audit & observability trajectory:

1. **Inbound batch (`input_ingested`)**: Atomically transitions claimed `kaly_switchboard_inbox` items to `consumed` and appends `input_ingested` (`{turn_id, phase: "turn_start" | "mid_run_steer", source_id, items: [{inbox_id, inbox_seq, arrived_at, priority, external_message_id, sender, text, attachments, metadata}], rendered_text}`).
2. **Context injections (`context_injected`)**: Records synthetic control-shell notices (`recovery_notice`, `machine_state_update`, `context_reset_notice`).
3. **Model generation step (`assistant_step`)**: Persists `{turn_id, step, provider_family?, model?, thinking, thought_signature, text, tool_calls, finish_reason, usage}` for each LLM step.
4. **Two-phase tool ledger (`kaly_tool_effects`) + `tool_call` / `tool_result`**:
   - **Before execution**: Synchronously insert `ToolEffect(tool_call_id, tool_name, idempotency_class, status="started")` and `ThreadEvent(event_type="tool_call", payload={turn_id, step, tool_call_id, tool_name, args, origin: "builtin" | "ext_mcp"})`;
   - **After execution** (or binary policy denial / cooperative cancel): Atomically update `ToolEffect`, append `ThreadEvent(event_type="tool_result", payload={turn_id, step, tool_call_id, tool_name, status: "completed" | "failed" | "policy_denied" | "cancelled" | "interrupted", output, artifact_id, sha256, truncated})` (spilling outputs above `trajectory_inline_max_bytes` to `ArtifactStore` while keeping an inline preview + SHA-256), and persist `Checkpoint(state="complete")`.
5. **Committed replies & turn outcomes (`reply_committed`, `turn_ended`, `cancelled`, `interrupted`)**:
   - Every committed Switchboard reply atomically writes `reply_committed` (`{turn_id, source_id, method: "direct_text" | "reply_tool", text, attachments}`) to `kaly_thread_events` and enqueues a durable row in `kaly_outbound_deliveries` (see [03-switchboard-and-streaming.md](./03-switchboard-and-streaming.md) §3);
   - Abnormal exits (exception, `force` cancel, worker crash, `worker_draining`) leave `ToolEffect(status="started")` objectively intact without fabricating outcomes.

### 2.2 Interruption Recovery and System-Injected Notices

When an `interrupted` `Thread` resumes:
1. **Provider protocol validity repair**: Scans the latest `Checkpoint` tail for unpaired `ToolCallPart`s (matching `ToolEffect(status="started")`) and synthesizes paired `ToolReturnPart`s marked `interrupted_without_observed_result` to satisfy OpenAI / Anthropic / Gemini message alternation rules.
2. **Structured interrupt notice**: Injects `[system:recovery]` listing the interruption timestamp, reason (`worker_crash | force_cancelled | worker_draining`), and unresolved `tool_call_id`s so the model verifies side effects before retrying non-idempotent actions.
3. **`Machine` state delta notice**: Whenever mounted `Machine`s, `rw`/`ro` permissions, statuses, or capabilities change relative to `last_machine_state_digest`, injects a concise `<machine_state_update>` block into the Turn input while keeping LLM `tools` JSON Schema frozen ([04-machine-and-sandbox.md](./04-machine-and-sandbox.md) §3.1). `MachineLostError` / `MachineUnavailableError` are surfaced honestly.

### 2.3 Lightweight Context Reset (`reset-context`, LD-9)

`kaly_thread_events` is the permanent faithful audit and observability ledger; `kaly_thread_checkpoints` is a disposable `pydantic-ai` working-memory cache. Kaly **does not** attempt fine-grained cross-harness or provider-opaque trajectory projection:
- On cold-GC expiry or explicit `POST /v3/threads/{id}/reset-context`, Kaly invalidates the current `Checkpoint` and seeds a clean baseline `Checkpoint` within the same `thread_id` from a **lightweight conversation summary + recent `input_ingested` / `reply_committed` window** in `kaly_thread_events`, recording `context_reset` and `context_injected(kind="context_reset_notice")` (plus any unresolved `ToolEffect(status="started")` marked `interrupted`).
- `thread_id`, `kaly_switchboard_sources`, `kaly_thread_machines`, and full `kaly_thread_events` history remain completely intact.

---

## 3. Non-Blocking Durable Wait Model & Binary Tool Policy (LD-2)

All external waits (HITL questions, external workflows, host-orchestrated subagents, background jobs) follow one non-blocking pattern:
- The tool or reply completes immediately and closes its `ToolReturnPart` (or commits a `reply_committed` question to the user's `source_id`), the `Thread` transitions cleanly to `idle` and releases its lease;
- When the external answer/callback arrives, the host posts it to `POST /v3/threads/{id}/inbox`, waking the `Thread` cleanly without protocol deadlocks.

Tool policies in `runtime_config.tool_policies` are strictly binary (**`allow | deny`**) across built-in runtime tools and configured upstream MCP tools:
- `allow` (default for standard tools): executes synchronously within the lease with two-phase `kaly_tool_effects`;
- `deny` (default for policy-gated machine lifecycle tools): fails closed immediately without executing and returns `{"error": "policy_denied", "tool_name": ...}`.

---

## 4. Dual-Mode Cancel, Simplified Switchboard Scheduling, and Loop Guardrails

### 4.1 Cooperative vs. Force Cancel

Persisted to `kaly_control_signals` by Gateway + nudged via `kaly:thread:{id}:control`:
- **`cooperative`**: Immediately closes new tool admission; aborts active LLM streaming or waits up to a bounded grace period (15–30s) for the current in-flight tool to finish and persist; releases leases and records `cancelled(mode="cooperative")` with a `complete` Checkpoint (degrading to `force` if grace expires).
- **`force`**: Immediately cancels the `asyncio.Task`, aborts the LLM HTTP stream, terminates cancellable OpenSOL operations if supported, releases leases in `finally`, leaves undecided `ToolEffect(status="started")` honest, and records `cancelled(mode="force")` with an `interrupted` Checkpoint.

### 4.2 Simplified Switchboard Scheduling with Future-Proof Protocol Boundary (D2)

To keep the v1 scheduler clean and predictable **while preserving the ability to add richer scheduling policies (e.g., deadline aging, per-source coalescing, fairness weights) later with zero breaking changes to the external API**:

1. **Locked external protocol boundary** (never needs to break when scheduling evolves):
   - `POST /v3/threads/{id}/inbox` accepts `source_id`, `priority: "low" | "normal" | "high" = "normal"`, `content`, `sender?`, `idempotency_key?`, `external_message_id?`, `metadata?`, returning `{inbox_id, thread_id, inbox_seq, source_id, priority, arrived_at, status}`;
   - `POST /v3/threads/{id}/poll` explicitly wakes an `idle` Thread to drain pending `low` items;
   - `POST /v3/threads/{id}/withdraw` withdraws unconsumed `pending` items by `inbox_id` or `external_message_id` (alias `message_id`);
   - `POST /v3/threads/{id}/sources` binds/updates `source_id` lines (`display_name?`, `writable=true`, `metadata?`), cleanly extensible with optional scheduling policy fields in future versions.
2. **Simplified internal v1 scheduling semantics**:
   - **Per-`source_id` strict causal FIFO**: Pending items on the same `source_id` are always consumed in ascending `inbox_seq` order, never inverted.
   - **`high` (Immediate Wake + Mid-Run Steer)**: Wakes `idle`/`interrupted` Threads immediately via `kaly:wake`. While `running`, publishes a `"steer"` nudge on `kaly:thread:{id}:control`; at the next safe step boundary, the Worker claims pending `high` items on the triggered `source_id` together with their unconsumed same-source FIFO prefix (`inbox_seq <= max_high_seq`).
   - **`normal` (Immediate Wake + Run-Boundary Queue)**: Wakes `idle`/`interrupted` Threads immediately. While `running`, emits no `"steer"` nudge; claimed at the next run boundary (choosing the source with the oldest pending `high`/`normal` `inbox_seq`, consuming all contiguous pending items on that source up to its latest `high`/`normal` item).
   - **`low` (Background / Poll-Driven Drain)**: Emits zero immediate wake or steer nudge while `idle`. Drained automatically post-run once no pending `high`/`normal` items remain (one `source_id` batch per continuation run, bounded by `max_contiguous_runs_per_lease`), or woken explicitly by `POST /v3/threads/{id}/poll`.
   - **Plain inbound framing**: Each ingested item renders concisely with `[source: <source_id> | seq: <inbox_seq> | at: <arrived_at> | from: <sender> | priority: <priority>]` (zero `due_at` deadline aging, zero `coalesce_low` switch, and zero `DEFERRED` dual-timestamp annotation in v1 — while `arrived_at` and monotonic `inbox_seq` remain persisted for seamless future upgrades).

### 4.3 Single-Thread Internal Loop Guardrails

Runaway single-thread loops (repeating identical failing tool calls or exceeding step/time budgets) are bounded directly inside the loop kernel via `UsageLimits(request_limit=...)`, per-turn wall-clock timeout budgets, and identical-tool-batch repeat detection.

---

## 5. Standard Compaction Semantics

Kaly applies standard two-tier **`TieredCompaction`** triggered automatically by token threshold or manually via `POST /v3/threads/{id}/compact`:
- **Tier 1 (`ClearToolResults`)**: Clears bulky historical tool outputs while protecting `exclude_tools = frozenset({"reply"})` so committed reply bodies remain intact in history.
- **Tier 2 (`SummarizingCompaction`)**: Summarizes older conversation turns past the verbatim retention window when triggered, never rewriting recent messages in place so KV Prompt Cache prefixes remain stable. *(With Scheme-2 streaming and the removal of `@to:` / `deliver_draft`, compaction requires zero draft-triple folding or egress text rewriting.)*

---

## 6. Intra-Turn Config Lock, Change Detection, and Cross-Provider Sanitization (LD-9)

Before starting a turn (or renewing a long turn, `purpose: "wake" | "renew"`), `kaly-worker` calls `AdmissionProvider` with `(namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose)`:
1. **Strict intra-turn lock**: Locks `runtime_config` for the entire turn (including mid-turn `steer`).
2. **Turn-boundary change audit**: If `config_hash` changed since `kaly_threads.last_config_hash`, updates `last_config_hash` and records `config_changed(from_hash, to_hash)` in `kaly_thread_events`.
3. **Cross-provider history sanitization**: When switching model provider families (e.g., Anthropic -> OpenAI / Gemini), strips provider-private opaque fields (`provider_details`, thinking signatures, encrypted reasoning blocks) from the loaded `Checkpoint` so the new provider accepts the history cleanly.
4. **Decoupled `Machine` seed lifecycle**: Routine config changes never destroy or recreate active mounted `Machine`s; rotating a `Machine` to a newer `Snapshot` is always an explicit host decision (`retire` + `create(source=snapshot)` + `mount`).
