# Kaly Runtime Design 02: Single-Thread Persistent Agent Loop Kernel

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-2 / LD-3 / LD-5 / LD-6 / LD-7 / LD-9 / LD-12 / LD-13**)

---

## 1. Responsibilities and Minimal 4-State Machine

The default built-in Agent Loop runs inside the `kaly-worker` process pool on `pydantic-ai` and `pydantic-ai-harness`, while a **Thread Runtime control shell** manages leases, checkpoints, non-blocking waits, the standalone `EgressGate`, on-demand `Machine` mounting, and config version switching. For external coding-agent harnesses (Claude Code / Codex / OpenCode / Pi), the same control shell drives **OAR** inside a designated `Machine` over the standalone Reverse-H2 Transport Channel ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3).

### 1.1 `Thread` (Stable Logical Identity) vs. `Checkpoint / Harness Session` (Disposable Physical Execution State)

Following the conceptual layering in [concepts.md](./concepts.md) §2, Kaly explicitly separates a `Thread`'s **stable logical execution identity** from its **disposable, replaceable physical execution state**:

| Layer | Backing Entities & Data | Stability and Mutation Semantics |
| --- | --- | --- |
| **`Thread` (Stable Logical Identity)** | `kaly_threads` (`resource_group_id`, optional opaque `profile_id`, `last_config_hash`), `Lease + fencing_token`, M:N `kaly_thread_machines` mounts, M:N `kaly_channel_members` memberships (`role`, `auto_wake`, per-channel `last_consumed_seq`), and continuous monotonic `kaly_thread_events` (including `transcript_input` / `transcript_output`) | **`thread_id` remains stable across dynamic Channel joins/leaves, turn-boundary runtime config changes, cold context rebuilds, and underlying harness switches** -- mounted `Machine`s, joined `Channel`s, and downstream subscriptions remain intact |
| **`Checkpoint / Harness Session` (Disposable Physical Execution State)** | `kaly_thread_checkpoints` with two physical localities: **`control_plane`** (Pydantic AI `ContinuableSnapshot` in PG, `host_machine_id = NULL`) or **`machine_local`** (OAR private session directory on a designated `rw` `host_machine_id`, with PG storing only pointer metadata; see [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3.3) | **Must be persisted within a turn** to protect tool side effects and crash recovery; **across turns, treated as a disposable, replaceable hot cache projection** -- on cold-GC expiry, corrupted-context reset, `host_machine_id` retirement/detachment/loss, or an underlying harness switch (e.g., Pydantic AI <-> Machine-hosted OAR), the old physical session is invalidated and a fresh baseline is deterministically rebuilt from `kaly_thread_events` (`transcript_input` / `transcript_output`) within the same `thread_id` per §2.3 (recording a `context_rebuilt` / `harness_session_rebuilt` / `harness_switched` audit event in `kaly_thread_events`) |

### 1.2 Minimal 4-State Machine

Per **LD-2**, Kaly **completely eliminates** `CallDeferred` / `ApprovalRequired`, `waiting_deferred`, and all blocking tool-approval state machines (`PendingAction`), leaving `Thread` with only 4 orthogonal states:

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> running : "deliver(wake) + acquire lease"
    running --> idle : "turn finished (@to reply / DONE) or cooperative cancel"
    running --> interrupted : "force cancel / worker crash / lease expired / worker draining"
    interrupted --> running : "resume (repair history + inject recovery notice)"
    idle --> archived : "resource_group retire / thread archive / tombstone"
    interrupted --> archived : "resource_group retire / thread archive / tombstone"
```

> Question-based HITL, conversational confirmations, Subagents, external orchestrators, and background jobs all follow the non-blocking pattern: tool calls close immediately upon dispatch, the Thread returns normally to `idle` (releasing its turn-scoped in-memory `MachineLease` and Thread Lease), and remains open to new messages, `steer`, or cancellation throughout the wait.

---

## 2. Continuous Checkpoints, `ToolEffect` Ledger, and Interruption/Rebuild Mechanisms

### 2.1 Checkpoint Granularity and Two-Phase Side-Effect Ledger

The runtime evaluates reusing the core abstractions of `pydantic_ai_harness.step_persistence` (`StepEvent`, `ContinuableSnapshot`, `ToolEffectRecord`), with every write guarded by a conditional `fencing_token` check:

1. **Per-channel consumption watermarks (`kaly_channel_members.last_consumed_seq`) and durable transcript events**: `kaly_channel_messages` is a multi-party, never-compacted objective fact log, whereas `kaly_thread_checkpoints` (`ContinuableSnapshot`) is the subjective working memory of a single Thread evolving under compaction. For each channel delivering waking or `steer` messages, the Worker catches up unread messages past `kaly_channel_members.last_consumed_seq` (bounding catch-up per channel), records a `transcript_input` event (`{channel_id, channel_message_id, channel_seq, from, origin, mentions, text, attachments}`) in `kaly_thread_events`, and atomically advances `kaly_channel_members.last_consumed_seq` alongside the Checkpoint under `fencing_token`, guaranteeing lossless catch-up after dormancy and zero duplicate injection after crash recovery.
2. **Model response and outbound transcript persistence**: Replies committed through `EgressGate` are atomically persisted to `kaly_channel_messages` and paired in the same transaction with a `transcript_output` event (`{channel_id, channel_message_id, channel_seq, mentions, text, attachments}`) in `kaly_thread_events`.
3. **Two-phase tool side-effect ledger (`kaly_tool_effects`)**:
   - **Before** tool execution: synchronously insert `ToolEffect(tool_call_id, tool_name, idempotency_class, status="started")`;
   - **After** tool execution: persist `ToolReturnPart`, atomically update `ToolEffect.status = "completed" | "failed"`, and save the latest `ContinuableSnapshot(state="complete")`.
4. **Honest recording on abnormal exit**: Whether terminated by a tool exception, forced cancellation (`force`), process crash, or `worker_draining` timeout release, any persisted `ToolEffect(status="started")` objectively preserves the fact that "the call was dispatched and its outcome was not observed" and never fabricates a success or failure result; drafts not yet committed through `EgressGate` remain solely inside this Thread's `interrupted` Checkpoint and never pollute the `Channel`.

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

### 2.3 Cross-Turn Context Rebuildability (`ThreadEvent` Transcript Rebuild)

Intra-turn execution relies on persisted `kaly_thread_checkpoints` and `kaly_tool_effects` to prevent replaying side effects after crashes. From a **cross-turn / long-term perspective**, however, as stated in §1.1, `Checkpoint / Harness Session` is **disposable, replaceable physical execution state** inside the same logical `Thread` identity and can be deterministically rebuilt from **`kaly_thread_events`** (`transcript_input` / `transcript_output` rows, indexed by partial index `ix_kaly_tev_thread_transcript_seq`) regardless of how many `Channel`s the `Thread` has joined or left over its lifetime. This supports: (1) cold Checkpoint pruning for long-dormant conversations; (2) one-click self-healing reset for corrupted context (`POST /v3/threads/{id}/rebuild-context`); (3) transparent recovery when a `machine_local` OAR Checkpoint's `host_machine_id` is retired, replaced, detached, or lost ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3.3); and (4) seamless underlying harness switching within the same `thread_id` (e.g., Pydantic AI <-> Machine-hosted OAR, without changing `thread_id` or remounting `Machine`s).

The rebuild pipeline consists of 4 fixed steps:
1. **Scan `kaly_thread_events` transcript projection**: Query `WHERE thread_id = :id AND event_type IN ('transcript_input', 'transcript_output') ORDER BY seq ASC` (using `ix_kaly_tev_thread_transcript_seq`). If history exceeds the context window, retain the latest `K` records verbatim and run one pass of `SummarizingCompaction` over older records.
2. **Role mapping and provider alternation normalization**: Map `transcript_input` entries to `[from: <kind>:<id> | channel: <channel_id> | seq: <channel_seq>]` (appending `| origin: <origin>` when `origin != "user"`) `UserPromptPart` entries, and map `transcript_output` entries to `ModelResponse(TextPart("@to: channel:<channel_id>\n<text>"))`. Merge adjacent `UserPromptPart` entries to satisfy strict provider alternation constraints.
3. **Inject an honest rebuild notice**: Insert `[system:context_rebuilt]` explicitly stating that context was rebuilt from `kaly_thread_events` up to `thread_seq=N` and that raw intermediate tool outputs from earlier completed turns were omitted, preventing the model from hallucinating prior tool details (if the Thread was `interrupted` and its Checkpoint was corrupted or lost, also merge a summary of any unresolved `kaly_tool_effects(status='started')`).
4. **Atomically commit the new baseline**: Persist the new `kaly_thread_checkpoints` record with `fencing_token` and append a `context_rebuilt` audit event; subsequent turns hit Prompt Cache directly without rebuilding again.

> **Multi-Channel Continuity Without Migration Hacks**: Because `Channel <-> Thread` is completely orthogonal (`M:N`) and context rebuild reads `kaly_thread_events` rather than a single `Channel`, a resident `Thread` can join or leave any number of same-`namespace` `Channel`s over its lifetime while remaining 100% deterministically rebuildable across all of its historical conversations (including channels it has since left or that have been archived).

---

## 3. Fully Non-Blocking Durable Wait Model & Binary Tool Policy (LD-2)

Every interaction that suspends the Agent Loop while waiting for an external result converges on a single pure-Channel pattern: **"close `ToolReturnPart` (returning a handle) + wake via `Channel` delivery"**:

### 3.1 Unifying External Waits Without Blocking State Machines

| Wait Type | `ToolReturnPart` / Egress on Dispatch | Thread State While Waiting | Wake Return Path |
| --- | --- | --- | --- |
| **Question / Conversational Confirmation HITL** | No special tool or approval table needed; the Agent posts its question or confirmation request to a joined `Channel` (`@to: channel:<id>` or `reply_to(to="channel:<id>", content=..., mentions=...)`) and finishes with `DONE` | `idle` (releases local `MachineLease`) | The human or peer reply is delivered to that `Channel`, waking the Thread |
| **Long-Running External `ExecutionActor` (Subagent / External Orchestrator / Background Job)** | `{"status": "dispatched", "actor_id": "external_actor:job_9"}` | `idle` (releases lease; can concurrently handle other inputs or mid-flight `handoff`) | Mid-flight `handoff` or terminal `report` from the child actor is delivered to a shared or dedicated pairwise `Channel` (where the external actor is a writable member), waking the parent Thread |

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

### 4.2 OAR-Style `deliver` and Steer Delivery Semantics

Unifies every entry point that delivers input to a Thread (because there is no blocking `waiting_deferred` state, all waiting periods are `idle`, avoiding blocking conflicts by construction):

| `when` Policy | Thread Is `idle` / `interrupted` | Thread Is `running` |
| --- | --- | --- |
| **`now` (default)** | Wakes the Thread and starts a new turn | Writes to `kaly_inbox_deliveries`; the lease-holding Worker drains the inbox in batch at the **next safe step boundary** (after `CallToolsNode` / before `before_model_request`) and injects messages as `steer` `UserPromptPart` entries prefixed with `[from: ...]` into the current turn |
| **`after_turn`** | Wakes the Thread and starts a new turn | Queues the delivery to trigger the next turn with priority once the current turn finishes naturally |
| **`when_idle`** | Wakes the Thread and starts a new turn | Delivers only after the current turn and all higher-priority queued inputs drain and the Thread returns to `idle` (suited for low-priority background notifications) |
| **`interrupt`** | Wakes the Thread and starts a new turn | If streaming from the LLM, aborts the in-flight model request (discarding uncommitted drafts while retaining already-delivered `reply_to` outputs); if executing a tool, performs a bounded wait or interrupts it, then merges the new input and starts the next step immediately |

- Every delivery carries an idempotent `input_id` and may be revoked before model consumption via `withdraw(input_id)`.
- If queued input goes unconsumed due to forced cancellation, crash, or `admission_denied`, the event stream explicitly records `input_dropped(input_id, reason)` so messages are never silently dropped.

### 4.3 Single-Thread Internal Loop Guardrails

Distinct from cross-agent anti-loop policies (**LD-11**, see [03-egress-and-messaging.md](./03-egress-and-messaging.md) §5), runaway loops **within a single Thread** (such as repeatedly calling a failing tool or exceeding step limits) are bounded directly by the loop kernel:
- Reuses `pydantic-ai` `UsageLimits(request_limit=...)` and a per-turn wall-clock timeout budget;
- Evaluates reusing `pydantic-ai-harness` built-ins `detect_loops`, `wrap_up_at_limits`, and `report_remaining_budget` to steer convergence and produce an explicit terminal outcome before exhausting step budgets inside a single Thread.

---

## 5. Compaction Semantics and Prompt Cache Protection

Kaly uses two-tier `TieredCompaction` (`ClearToolResults` + `SummarizingCompaction`) designed for the dual-track egress protocol ("direct plain-text `@to:` + `reply_to` + `deliver_draft`", **LD-3**):

1. **Direct plain-text replies**:
   - Kept **verbatim** in model conversation history as `ModelResponse(TextPart("@to: channel:<channel_id>\n<content>"))` (preserving provider Prompt Cache prefix stability while reinforcing `@to:` compliance through in-context bootstrapping);
   - Frontend rendering and `kaly_channel_messages` store only the stripped clean body alongside persisted `mentions`.
2. **Treating `reply_to` (and `deliver_draft`) as formal replies rather than disposable tool calls**:
   - **Tier 1 (`ClearToolResults`)**: Configures `exclude_tools=frozenset({"reply_to", "deliver_draft"})` so reply bodies stored in `ToolCallPart.args` are protected from being cleared like ordinary tool outputs.
   - **Tier 2 (`SummarizingCompaction` / history window trimming boundary)**: **Performs normalization only when compaction actually triggers** (never rewriting prior messages in place on every step, protecting Prompt Cache hit rates), folding delivered `reply_to(to, content, mentions?, attachments?)` call-plus-receipt pairs and `(held_draft -> private correction -> deliver_draft(draft_id, to, mentions?))` triples into equivalent `@to: channel:<channel_id>\n<content>` formal reply records for summary generation and retention-window calculation.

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
