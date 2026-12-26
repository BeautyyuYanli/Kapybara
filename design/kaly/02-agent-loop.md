# Kaly Runtime Design 02: Single-Thread Persistent Agent Loop Kernel

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-2 / LD-3 / LD-5 / LD-6 / LD-7 / LD-9 / LD-12 / LD-13**)

---

## 1. Responsibilities and Minimal 4-State Machine

The default built-in Agent Loop runs inside the `kaly-worker` process pool on `pydantic-ai` and `pydantic-ai-harness`, while a **Thread Runtime control shell** manages leases, `Switchboard v1` (`source_id`-isolated `Priority × Timeline`) consumption and egress, faithful trajectory recording, checkpoints, non-blocking waits, on-demand `Machine` mounting, and config version switching. For external coding-agent harnesses (Claude Code / Codex / OpenCode / Pi), the same control shell drives **OAR** inside a designated `Machine` over the standalone Reverse-H2 Transport Channel ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3).

### 1.1 `Thread` (Stable Logical Identity & Faithful Trajectory Owner) vs. `Checkpoint / Harness Session` (Disposable Physical Execution State)

Following the conceptual layering in [concepts.md](./concepts.md) §2, Kaly explicitly separates a `Thread`'s **stable logical execution identity and faithful trajectory ledger** from its **disposable, replaceable physical execution state**, and decouples `Thread` completely from `Channel` via **`Switchboard v1`**:

| Layer | Backing Entities & Data | Stability and Mutation Semantics |
| --- | --- | --- |
| **`Thread` (Stable Logical Identity & Faithful Trajectory Owner)** | `kaly_threads` (`resource_group_id`, optional opaque `profile_id`, `last_config_hash`), `Lease + fencing_token`, M:N `kaly_thread_machines` mounts, 1 `SwitchboardEndpoint` (`"thread:<thread_id>"` multiplexing isolated `source_id` lines on `Switchboard v1`), two-phase `kaly_tool_effects`, and continuous monotonic **`kaly_thread_events` (complete, faithful agent trajectory ledger)** | **`thread_id` remains stable across dynamic `source_id` bindings/unbindings, turn-boundary runtime config changes, cold context rebuilds, and underlying harness switches** -- mounted `Machine`s, bound `Switchboard` sources, and downstream subscriptions remain intact; **`Thread` has zero awareness of `Channel`s** |
| **`Checkpoint / Harness Session` (Disposable Physical Execution State)** | `kaly_thread_checkpoints` (`last_folded_event_seq`) with two physical localities: **`control_plane`** (Pydantic AI `ContinuableSnapshot` in PG, `host_machine_id = NULL`) or **`machine_local`** (OAR private session directory on a designated `rw` `host_machine_id`, with PG storing only pointer metadata; see [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3.3) | **Must be persisted within a turn** to protect tool side effects and crash recovery; **across turns, treated as a disposable, replaceable hot cache** -- on cold-GC expiry, corrupted-context reset, `host_machine_id` retirement/detachment/loss, or an underlying harness switch (e.g., Pydantic AI <-> Machine-hosted OAR), the old physical session is invalidated and a fresh baseline is rebuilt via **pragmatic best-effort projection** from `kaly_thread_events` within the same `thread_id` per §2.3 (gracefully ignoring or degrading trajectory items that the target harness/provider cannot reconstruct, without ever limiting what `kaly_thread_events` records) |

### 1.2 Minimal 4-State Machine

Per **LD-2**, Kaly **completely eliminates** `CallDeferred` / `ApprovalRequired`, `waiting_deferred`, and all blocking tool-approval state machines (`PendingAction`), leaving `Thread` with only 4 orthogonal states:

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> running : "Switchboard v1 wake (high / normal / due low / explicit poll) + acquire lease"
    running --> idle : "queue empty (after Tier A & Tier B continuation) or cooperative cancel"
    running --> interrupted : "force cancel / worker crash / lease expired / worker draining"
    interrupted --> running : "resume (repair history + inject recovery notice)"
    idle --> archived : "resource_group retire / thread archive / tombstone"
    interrupted --> archived : "resource_group retire / thread archive / tombstone"
```

> Question-based HITL, conversational confirmations, Subagents, external orchestrators, and background jobs all follow the non-blocking pattern: tool calls close immediately upon dispatch, the Thread returns normally to `idle` (releasing its turn-scoped in-memory `MachineLease` and Thread Lease), and remains open to new messages, `steer`, or cancellation throughout the wait.

---

## 2. Faithful Trajectory Ledger (`kaly_thread_events`), `ToolEffect` Ledger, and Best-Effort Rebuild

### 2.1 Faithful Trajectory Recording and Two-Phase Side-Effect Ledger

Every state mutation inside a `Thread` run is guarded by a conditional `fencing_token` check, and **`kaly_thread_events` records the complete, faithful agent execution trajectory** across both `pydantic-ai` (`control_plane`) and `oar` (`machine_local`):

1. **`Switchboard v1` inbound ingestion (`input_ingested`) and dual-timestamp causal framing**:
   - The Worker claims the next scheduled batch from `Switchboard v1` (`endpoint_id = "thread:<thread_id>"`, zero `Channel` table reads inside `kaly.loop`).
   - Within the same transaction, `kaly_switchboard_inbox` items transition to `consumed` (updating `kaly_switchboard_endpoints.max_consumed_inbox_seq`), and an `input_ingested` event (`{turn_id, phase: "turn_start" | "mid_run_steer", source_id, items: [{inbox_id, inbox_seq, arrived_at, deferred_out_of_order, prior_max_inbox_seq, priority, external_message_id, sender, text, attachments, metadata}], rendered_text}`) is persisted to `kaly_thread_events`.
   - Whenever cross-source priority preemption causes an earlier item (`inbox_seq < prior_max_consumed_inbox_seq`) to be read after a newer item, its header explicitly annotates `[at: <arrived_at> (DEFERRED: occurred earlier than already-processed seq <= N)]` to prevent temporal hallucination.
2. **System & environment context injections (`context_injected`)**:
   - Every synthetic prompt injected by the control shell (`recovery_notice`, `machine_state_update`, `egress_recovery_prompt`, `context_rebuilt_notice`) is recorded as a `context_injected` event in `kaly_thread_events`.
3. **Complete model reasoning & generation steps (`assistant_step`)**:
   - Every LLM/harness step persists `assistant_step` (`{turn_id, step, harness_type, provider_family?, model?, thinking, thought_signature, text, tool_calls, finish_reason, usage}`) — capturing full reasoning (`thinking` / `thought_signature`) and intermediate assistant commentary before tool calls across both built-in LLM streaming and accumulated OAR `thinking_delta` / `text_delta` segments.
4. **Two-phase tool side-effect ledger (`kaly_tool_effects`) & faithful `tool_call` / `tool_result` trajectory**:
   - **Before** tool execution: synchronously insert `ToolEffect(tool_call_id, tool_name, idempotency_class, status="started")` and `ThreadEvent(event_type="tool_call", payload={turn_id, step?, tool_call_id, tool_name, args, origin: "builtin" | "runtime_mcp" | "ext_mcp" | "oar_native"})`;
   - **After** tool execution (or policy denial / cooperative cancellation): atomically update `ToolEffect` (when started), persist `ThreadEvent(event_type="tool_result", payload={turn_id, step?, tool_call_id, tool_name, status: "completed" | "failed" | "policy_denied" | "cancelled" | "interrupted", output, artifact_id, sha256, truncated})` (spilling outputs above `trajectory_inline_max_bytes` to `ArtifactStore` when configured while keeping an inline preview + SHA-256 digest), and save `ContinuableSnapshot(state="complete")`.
5. **Egress & formal reply recording (`egress_held`, `reply_committed`, `turn_silent_done`)**:
   - `VIOLATION_HOLD` drafts persist `egress_held` (`{turn_id, step?, draft_id, reason, held_text}`); silent `DONE` turns persist `turn_silent_done` (`{turn_id, step}`); replies committed through `SwitchboardEgressGate` atomically persist `reply_committed` (`{turn_id, source_id, method: "stream" | "reply_tool" | "deliver_draft", text, attachments, external_message_id?, receipt}`).
6. **Honest recording on abnormal exit**: Whether terminated by a tool exception, forced cancellation (`force`), process crash, or `worker_draining` timeout release, any persisted `ToolEffect(status="started")` objectively preserves the fact that "the call was dispatched and its outcome was not observed" and never fabricates a success or failure result; uncommitted drafts remain quarantined off downstream `Switchboard` sinks.

### 2.2 Interruption Recovery and System-Injected Notices

When an `interrupted` Thread is woken again to resume execution:

1. **Provider protocol validity repair (`is_provider_valid`)**: Scan the tail of the latest snapshot for unpaired `ToolCallPart` entries (corresponding to `ToolEffect.status == "started"` or forced truncation). Synthesize a matching `ToolReturnPart` (marked `interrupted_without_observed_result`) for each dangling call to satisfy OpenAI / Anthropic / Gemini message pairing constraints.
2. **Structured interrupt recovery notice**: Before the recovery turn starts, inject an explicit system recovery message into model context:

```text
[system:recovery]
The previous execution was interrupted at 2026-12-15T05:10:02Z (reason: worker_crash | force_cancelled | worker_draining).
The following tool calls had been dispatched before interruption and their outcomes were not recorded:
- call_id=tc_042 tool=shell_run (side effects may already have occurred)
Verify current state before retrying any non-idempotent action.
```

3. **`Machine` state delta & loss notice (coordinated with LD-7 / LD-12)**: Whenever mounted `Machine`s, `rw`/`ro` permissions, statuses (`retired` / `detached`), or capabilities change relative to `last_machine_state_digest`, Kaly injects a concise `<machine_state_update>` delta into the Turn input while keeping LLM `tools` definitions frozen ([04-machine-and-stub.md](./04-machine-and-stub.md) §3.1). If `acquire` raises `MachineLostError` (unilateral reclamation of a `managed` sandbox) or `MachineUnavailableError` (unreachable `attached` host), the error is surfaced honestly to the model/caller without silently fabricating an empty machine. Phase 1 does not implement cross-sleep physical reboot detection.
4. **Recovery policy**: Never blindly replay undecided non-idempotent tool calls automatically; configurable by policy to either continue running with the recovery notice above (so the model inspects state before acting) or pause awaiting human/upstream confirmation.

### 2.3 Pragmatic Best-Effort `Checkpoint` Rebuild Over the Faithful Trajectory

Intra-turn execution relies on `kaly_thread_checkpoints` and `kaly_tool_effects` to prevent replaying side effects after crashes. Across turns, `Checkpoint / Harness Session` is **disposable physical working memory** inside the same logical `Thread`, while **`kaly_thread_events` is the permanent faithful trajectory ledger**. Recording fidelity and rebuild projection are explicitly decoupled:

- **Write-time invariant**: `kaly_thread_events` always records the full trajectory (§2.1) without censoring or discarding fields for cross-provider or cross-harness compatibility.
- **Rebuild-time invariant (`rebuild_context_from_thread`)**: Performs a **best-effort projection** from `kaly_thread_events` (`ORDER BY seq ASC`) onto a valid baseline `Checkpoint` for the target `(harness_type, provider_family)` — supporting cold Checkpoint pruning, corrupted-context self-healing (`POST /v3/threads/{id}/rebuild-context`), OAR `host_machine_id` loss/retirement recovery ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3.3), and seamless `pydantic_ai <-> oar` harness switching:
  1. **Scan `kaly_thread_events` trajectory**: Reconstructs `input_ingested` user prompts, compatible completed `(assistant_step -> tool_result)` sequences within the recent verbatim window, and `reply_committed` (`@to: <source_id>\n<text>`) outputs; compacts older history via `SummarizingCompaction` when exceeding the window.
  2. **Graceful degradation of irreconstructible elements**: Safely strips, summarizes, or ignores trajectory records that cannot be cleanly replayed on the target runtime (such as foreign-provider `thought_signature` / incompatible `thinking` blocks, incomplete or `oar_native`-only sub-steps during an `oar -> pydantic_ai` switch, internal `egress_held` violation retry loops, or bulky historical `tool_result` blobs), normalizing provider message alternation.
  3. **Honest rebuild notice & unresolved `ToolEffect` merge**: Appends `context_injected(kind="context_rebuilt_notice")` (`[system:context_rebuilt]`) summarizing the projection boundary `seq=N`, any omitted/degraded trajectory details, and any unresolved `kaly_tool_effects(status='started')` repaired to `interrupted`.
  4. **Atomic baseline commit**: Persists the new `kaly_thread_checkpoints(last_folded_event_seq=N)` record under `fencing_token` alongside a `context_rebuilt` / `harness_switched` / `harness_session_rebuilt` event.

> **Source-Isolated Continuity Without `Channel` Coupling**: Because `kaly_thread_events` stores self-contained `source_id` trajectory records, a `Thread` remains rebuildable even after `source_id` lines are unbound or upstream `Channel`s are archived or purged.

---

## 3. Fully Non-Blocking Durable Wait Model & Binary Tool Policy (LD-2)

Every interaction that suspends the Agent Loop while waiting for an external result converges on a single non-blocking pattern: **"close `ToolReturnPart` (returning a handle) + wake via `Switchboard v1` delivery (directly or bridged from a `Channel`)"**:

### 3.1 Unifying External Waits Without Blocking State Machines

| Wait Type | `ToolReturnPart` / Egress on Dispatch | Thread State While Waiting | Wake Return Path |
| --- | --- | --- | --- |
| **Question / Conversational Confirmation HITL** | No special tool or approval table needed; the Agent sends its question or confirmation request to a writable `source_id` (`@to: <source_id>` or `reply(source_id="<id>", content=...)`) and finishes with `DONE` | `idle` (releases local `MachineLease`) | The human or peer reply arrives on that `source_id` via `Switchboard v1` (directly or bridged from a `Channel`), waking the Thread |
| **Long-Running External `ExecutionActor` (Subagent / External Orchestrator / Background Job)** | `{"status": "dispatched", "actor_id": "external_actor:job_9"}` | `idle` (releases lease; can concurrently handle other `source_id` inputs or mid-flight `high` `steer`) | Mid-flight `handoff` or terminal `report` from the child actor is enqueued onto a `Switchboard v1` `source_id` line (or a bridged `Channel`), waking the parent Thread |

### 3.2 Binary Tool Policy Enforcement (`allow | deny`)

Kaly keeps runtime tool gating strictly binary (`allow | deny`) in `runtime_config.tool_policies` across both native tools and proxied MCP tools (`/mcp/ext/{server_id}`):
- **`allow`** (default when unconfigured): executes synchronously inside the Thread's lease and records two-phase `kaly_tool_effects`.
- **`deny`**: fails closed immediately without executing the tool and returns a structured `{"error": "policy_denied", "tool_name": ...}` `ToolReturnPart` so the model can inform the user or pick a permitted alternative. If a host workflow requires human confirmation before a sensitive operation, the Agent asks conversationally in a `Channel` (or calls a host-provided custom tool) rather than relying on a kernel-side blocking approval ledger.

---

## 4. Dual-Mode Cancel, Steer, and Single-Thread Internal Loop Guardrails

### 4.1 Cooperative vs. Force Cancel

After persisting `kaly_control_signals`, the Gateway nudges the lease-holding Worker via `kaly:thread:{thread_id}:control`:

| Mode | Trigger Scenarios | Worker Behavior | Final Checkpoint |
| --- | --- | --- | --- |
| **`cooperative`** | Gracefully stop at a safe boundary while minimizing half-finished side effects | 1) Immediately close new tool admission so no further tool calls launch;<br/>2) If streaming text, abort the upstream LLM stream immediately; if executing a tool, wait within a bounded grace period (e.g., 15-30s) for the current tool to finish and persist its result;<br/>3) Release the turn's in-memory `MachineLease` and Thread Lease, and record `cancelled(mode=cooperative)` | Preserves `complete` whenever possible; automatically degrades to `force` if the grace period expires |
| **`force`** | Immediate stop-loss (hard stop, timeout, revocation, `ResourceGroup` retirement) | 1) Immediately cancel the `asyncio.Task`, abort the LLM HTTP stream, terminate only this `Thread`'s active `Machine` command / OAR runner process group, and destroy only this `Thread`'s isolated `TransportTunnel` (`DELETE /v1/tunnels/{tunnel_id}`, **on a shared `Machine`, never disturbing peer `Thread`s' processes or tunnels**);<br/>2) In `finally`, release the turn's in-memory `MachineLease` and Thread Lease; unfinished tools retain `ToolEffect(status="started")`;<br/>3) Record `cancelled(mode=force)` | `interrupted` (automatically injects the interrupt notice on next resume) |

### 4.2 `Switchboard v1` `Priority × Timeline` Scheduling, Mid-Run Steer, and Post-Run Continuation

Every inbound delivery to `endpoint_id = "thread:<thread_id>"` on `Switchboard v1` assigns a monotonic `inbox_seq`, `arrived_at`, `priority` (`low | normal | high`), and `due_at`, governing scheduling across `idle` and `running` states:

- **`high` (Immediate Wake + Mid-Run Preemptive Steer)**:
  - `due_at = arrived_at`. Wakes `idle` / `interrupted` `Thread`s immediately via `kaly:wake`.
  - When `running`: publishes a `"steer"` nudge on `thread_control_key(thread_id)`. At the next safe step boundary, `claim_mid_run_steer` consumes **only** `source_id`s having pending `high` items, automatically promoting each triggered source's unconsumed causal prefix (`inbox_seq <= max_high_seq_on_source`) in `inbox_seq ASC` order so same-source antecedents are never inverted.
- **`normal` (Immediate Wake + Non-Preemptive Run-Boundary Queueing)**:
  - `due_at = arrived_at`. Wakes `idle` / `interrupted` `Thread`s immediately via `kaly:wake`.
  - When `running`: emits **zero `"steer"` nudge** so the active run finishes undisturbed; scheduled in **`Tier A`** at the next run boundary ordered by `(has_pending_high DESC, min_due_at ASC, min_inbox_seq ASC)` (one `source_id` per run, consuming its causal prefix up to `max_due_inbox_seq`).
- **`low` (Poll / Deadline-Aged Wake + Post-Run Sequential Continuation)**:
  - `due_at = arrived_at + low_max_defer_seconds` (when configured on `kaly_switchboard_endpoints`, else `NULL`). Emits **zero immediate `kaly:wake` or `"steer"` nudge**.
  - **While `idle`**: if `due_at` is set, arms `kaly_threads.next_wake_at = min(due_at)` so `claim_pending_threads` wakes the `Thread` on poll expiry (or on explicit `POST /v3/switchboard/endpoints/{id}/poll` / `POST /v3/threads/{id}/poll`).
  - **Deadline aging into `Tier A`**: once `due_at IS NOT NULL AND now >= due_at`, the overdue `low` item ages into `Tier A` at run boundaries, competing fairly by `due_at ASC, inbox_seq ASC` against newly arriving `normal` items so `low` work neither interrupts mid-run nor starves indefinitely.
  - **Post-run `Tier B` drain**: after an active run completes cleanly, **if and only if `Tier A` is empty**, the lease-holding Worker selects the oldest pending `low` `source_id` (`min_inbox_seq ASC`), consuming its contiguous `low` window (`coalesce_low = true`, default) or strictly `LIMIT 1` oldest item (`coalesce_low = false`, discrete ticket queue) to continue the `Thread`, re-checking `Tier A` after every single run (bounded by `max_contiguous_runs_per_lease` for multi-thread Worker fairness).
- **Withdraw & honest drop tracking**: Pending unconsumed `kaly_switchboard_inbox` items may be withdrawn by `inbox_id` or `external_message_id` (alias `message_id`) via `POST /v3/switchboard/endpoints/{id}/withdraw` / `POST /v3/threads/{id}/withdraw`. Items left unconsumed on `admission_denied` transition to `dropped` with an explicit `input_dropped` `ThreadEvent`.

### 4.3 Single-Thread Internal Loop Guardrails

Distinct from cross-agent anti-loop policies (**LD-11**, see [03-egress-and-messaging.md](./03-egress-and-messaging.md) §5), runaway loops **within a single Thread** (such as repeatedly calling a failing tool or exceeding step limits) are bounded directly by the loop kernel:
- Reuses `pydantic-ai` `UsageLimits(request_limit=...)` and a per-turn wall-clock timeout budget;
- Evaluates reusing `pydantic-ai-harness` built-ins `detect_loops`, `wrap_up_at_limits`, and `report_remaining_budget` to steer convergence and produce an explicit terminal outcome before exhausting step budgets inside a single Thread.

---

## 5. Compaction Semantics and Prompt Cache Protection

Kaly uses two-tier `TieredCompaction` (`ClearToolResults` + `SummarizingCompaction`) designed for `Switchboard v1`'s dual-track egress protocol ("direct plain-text `@to: <source_id>` + `reply` + `deliver_draft`", **LD-3**):

1. **Direct plain-text replies**:
   - Kept **verbatim** in model conversation history as `ModelResponse(TextPart("@to: <source_id>\n<content>"))` (preserving provider Prompt Cache prefix stability while reinforcing `@to:` compliance through in-context bootstrapping);
   - Downstream `SwitchboardReplySink` consumers (such as `ChannelSwitchboardSink`) receive only the stripped clean body.
2. **Treating `reply` (and `deliver_draft`) as formal replies rather than disposable tool calls**:
   - **Tier 1 (`ClearToolResults`)**: Configures `exclude_tools=frozenset({"reply", "deliver_draft"})` so reply bodies stored in `ToolCallPart.args` are protected from being cleared like ordinary tool outputs.
   - **Tier 2 (`SummarizingCompaction` / history window trimming boundary)**: **Performs normalization only when compaction actually triggers** (never rewriting prior messages in place on every step, protecting Prompt Cache hit rates), folding delivered `reply(source_id, content, attachments?)` call-plus-receipt pairs and `(held_draft -> private correction -> deliver_draft(draft_id, source_id))` triples into equivalent `@to: <source_id>\n<content>` formal reply records for summary generation and retention-window calculation.

---

## 6. Intra-Turn Config Lock, Change Detection, and Cross-Provider History Sanitization (LD-9)

Before starting a new turn from `idle` / `interrupted`, the Worker calls the `AdmissionProvider` SPI ([05-interfaces.md](./05-interfaces.md) §3) with `(namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose)` (`purpose: "wake" | "renew"`) to obtain the effective Turn execution configuration `(config_hash, runtime_config, ephemeral_credentials)`. Any host-side version release or pinning policy is resolved entirely inside the host's `AdmissionProvider` — Kaly enforces only the runtime-intrinsic Turn invariants below:

1. **Strict intra-turn lock & turn-boundary change detection**:
   - **Strict intra-turn lock**: Throughout an entire turn (including mid-turn `steer` injections), strictly lock the `runtime_config` captured at turn start and never switch mid-turn;
   - **Change audit**: If `config_hash` returned by `AdmissionProvider` differs from `kaly_threads.last_config_hash`, update `last_config_hash` before entering the turn and record a `config_changed(from_hash, to_hash)` audit event in `kaly_thread_events`.
2. **Cross-model-provider history sanitization**:
   - If the new configuration switches the underlying model provider (e.g., Anthropic -> OpenAI / Gemini), the loop loads Checkpoint message history and automatically strips provider-private opaque fields (`provider_details`, thinking signatures, encrypted reasoning blocks, etc.) so the new provider API does not return HTTP 400;
   - A provider/prompt change incurs a Prompt Cache miss only on the **first turn** after the change; subsequent turns regain steady cache hits on the new system prefix.
3. **Decoupling runtime config from mounted `Machine` seeds**:
   - Execution settings (prompt / model / tools / budgets) take effect directly at turn boundaries. Updating a default `Snapshot` seed in `runtime_config` **never automatically destroys or recreates existing mounted `Machine`s** (protecting in-progress `/workspace` state); newly provisioned `Machine`s accept the unified `source` (`{"kind": "snapshot", "snapshot_id": ...}`), while any host that wants a breaking environment rebuild compares `machine.base_snapshot_id` and explicitly rotates the `Machine` via `retire` + `create` + `mount` (see [04-machine-and-stub.md](./04-machine-and-stub.md) §2.4).
