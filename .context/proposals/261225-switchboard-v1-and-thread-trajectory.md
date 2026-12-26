# Proposal: `Switchboard v1` (`source_id`-Isolated `Priority × Timeline` Inbox/Reply Framework) and Faithful `Thread` Trajectory Ledger

## 1. Scope and Architectural Goals

This proposal extracts `source_id`-isolated message ingress, `Priority × Timeline` scheduling, and `source_id`-routed streaming/reply egress into a standalone first-class Kaly runtime concept and framework—**`Switchboard` (`Switchboard v1`)**—standing alongside `Channel` and `Thread` in [concepts.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/concepts.md), and upgrades `Thread`'s event log (`kaly_thread_events`) into a **faithful, complete agent trajectory ledger** decoupled from `Checkpoint` rebuild constraints:

1. **First-Class Peer Concept: `Switchboard` (`Switchboard v1`)**:
   - Elevated into [concepts.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/concepts.md) alongside `ResourceGroup`, `Machine`, `Channel`, `Thread`, and `Checkpoint` (expanding Kaly from 5 to **6 core runtime primitives**).
   - Owns `source_id`-isolated duplex communication lines (`kaly_switchboard_endpoints`, `kaly_switchboard_sources`), self-contained `Priority × Timeline` inbound queuing (`kaly_switchboard_inbox`), and `source_id`-routed streaming delta + reply gating (`SwitchboardEgressGate`).
   - Implemented as an isolated subsystem (`apps/kaly/server/src/kaly/switchboard/`, public contract `kaly.switchboard.v1`) with **zero imports** of `Thread` (`kaly.loop`) or `Channel` (`kaly.member` / `kaly.egress.router`).
2. **Symmetric Decoupling of `Thread` and `Channel` via `Switchboard v1`**:
   - In v1, **`Thread`** and **`Channel`** independently plug into `Switchboard v1` without referencing each other's schemas, state machines, or domain concepts:
     - **`Thread` plugs into `Switchboard v1` as a Consumer & Replier Endpoint**: sees only named `source_id` lines delivering prioritized, timeline-ordered batches, and emits streaming deltas and replies back to `source_id` (or `DONE`). `kaly.loop` removes all `Channel`, `ChannelMember`, `ChannelMessage`, `hop_count`, and `auto_wake_credits` imports and removes built-in `Channel` inspection tools from the core `Thread` tool catalog.
     - **`Channel` plugs into `Switchboard v1` as a Source Producer & `SwitchboardReplySink` (`kaly/channel_switchboard.py`)**: maps multi-party `Channel` memberships and wakes onto `"channel:<channel_id>"` lines on `Switchboard v1`, and commits outbound `"channel:<channel_id>"` replies back through `ChannelMemberService` while encapsulating `reply_to`, `hop_count`, and `ResourceGroup` credits entirely on the `Channel` side.
     - **Zero-`Channel` Direct Mode**: Host control planes can bind direct `source_id` lines (e.g. `"direct:host"`, `"cron:nightly"`, `"backlog:lint"`) on `Switchboard v1` and exchange messages with a `Thread` without creating any `Channel`.
3. **Unified `Priority × Timeline` Scheduling (`low | normal | high` × `inbox_seq` / `due_at`)**:
   - Reconciles priority preemption with stateful conversational causality through four laws: **(1) Ground-Truth Monotonic Event Timeline (`inbox_seq`, `arrived_at`)**, **(2) Intra-`source_id` Strict Causal FIFO & Prefix Promotion**, **(3) Three-Tier Valve + `due_at` Deadline Aging** (`high` mid-run `steer`; `normal` immediate run-boundary; `low` poll/deadline-aged + post-run sequential drain when due work is empty), and **(4) Dual-Timestamp (`DEFERRED`) Out-of-Order Annotation**.
4. **Faithful `Thread` Trajectory Recording vs. Pragmatic Best-Effort `Checkpoint` Rebuild**:
   - `kaly_thread_events` faithfully records the complete agent trajectory across both `pydantic_ai` (`control_plane`) and `oar` (`machine_local`) runs—capturing inbound batches, system/environment context injections, full model `thinking` / `thought_signature` / intermediate `text` / `tool_calls`, full `tool_result` outputs (including `policy_denied`, `cancelled`, and `interrupted` outcomes), held egress drafts, silent `DONE` completions, and committed replies.
   - `Checkpoint` rebuild (`rebuild_context_from_thread`) is explicitly decoupled from recording fidelity: rebuild performs a **best-effort projection** onto the target harness/provider, degrading or skipping irreconstructible trajectory elements (such as cross-provider incompatible `thought_signature`s, incomplete OAR sub-steps, or internal egress-retry drafts) with an honest `[system:context_rebuilt]` notice, while the recorded trajectory in `kaly_thread_events` remains lossless.

---

## 2. Conceptual Elevation in `design/kaly/concepts.md` (Six Core Runtime Primitives)

### 2.1 Six-Primitive Overview Topology

```text
[External Host Control Plane / Member Clients]
  Control Plane (/v3/*, WS /v3/stream) · Member Plane (/v3/member/*, WS /v3/member/stream, kaly_member)

========================================================================================================

[Kaly Standalone Runtime (Sole Isolation Key: namespace · Zero Static Credentials)]
Namespace
  └── ResourceGroup (flat lifecycle fate-sharing & anti-loop credit scope; never an isolation wall)
        ├── 0..N  Machine      (logical execution & tool environment: managed | attached)
        ├── 0..N  Channel      (multi-party shared durable message bus; Member Plane; to/reply_to/hop_count)
        ├── 0..N  Switchboard  (Switchboard v1: source_id-isolated Priority×Timeline Inbox & Reply exchange)
        └── 0..N  Thread       (single-agent execution identity, single-writer lease & faithful trajectory log)
                    ├── kaly_thread_events (faithful complete agent trajectory ledger)
                    ├── kaly_tool_effects  (two-phase tool side-effect ledger; binary allow | deny policy)
                    └── Checkpoint         (disposable physical working-memory cache; best-effort rebuildable)
```

### 2.2 Peer Concept Positioning (`Channel` vs. `Switchboard v1` vs. `Thread` vs. `Checkpoint`)

| Concept | Role & Cardinality | Core Responsibilities and Strict Boundaries |
| --- | --- | --- |
| **`ResourceGroup`** | Flat owner inside `namespace` (`active \| retired`) | Synchronized fate-sharing retirement and optional anti-loop credit pool (`auto_wake_credits` / `auto_wake_paused`). Imposes zero access wall within the same `namespace`. |
| **`Machine`** | Single owner RG; `M:N` mounted by `Thread`s | Logical execution & tool environment (`managed \| attached`, 4 honest states `active \| retired \| destroyed \| detached`), transparent physical sleep/wake, live `Fork` + immutable `Snapshot`, Reverse-H2 Transport & OAR host support. |
| **`Channel`** | Single owner RG; `M:N` joined by external/internal members | **Multi-party shared room bus** (`active \| archived`): owns `kaly_channel_members`, immutable `kaly_channel_messages`, structured `to` / `reply_to` room addressing, `targeted \| moderator \| broadcast` wake routing, causal `hop_count` + quiet-channel credit recovery, and external Member Plane (`/v3/member/*`, `WS /v3/member/stream`, signed webhooks). **Unaware of `Thread` leases, turns, tools, or checkpoints; connects to `Thread`s solely by plugging into `Switchboard v1`.** |
| **`Switchboard` (`Switchboard v1`)** | Single owner RG per Endpoint; multiplexes `0..K` isolated `source_id` lines | **`source_id`-isolated duplex Inbox / Reply & `Priority × Timeline` exchange framework**: owns `SwitchboardEndpoint`s (`kaly_switchboard_endpoints`), bound `source_id` lines (`kaly_switchboard_sources`), self-contained prioritized timeline inbox (`kaly_switchboard_inbox`: `low \| normal \| high`, `inbox_seq`, `arrived_at`, `due_at`), the 4-law `Priority × Timeline` dequeue engine, and `source_id`-routed streaming delta + reply gating (`SwitchboardEgressGate`). **Unaware of both multi-party `Channel` room rules and internal `Thread` LLM/OAR execution details.** |
| **`Thread`** | Single owner RG; plugs into 1 `SwitchboardEndpoint` & `0..N` `Machine`s | **Single-agent logical execution identity & faithful trajectory owner** (`idle \| running \| interrupted \| archived`): owns the single-writer `Lease + fencing_token`, two-phase `kaly_tool_effects`, and **`kaly_thread_events` (complete, faithful agent trajectory ledger across `pydantic_ai` and `oar`)**. Consumes scheduled `source_id` batches from `Switchboard v1` and replies to `source_id` via `Switchboard v1`, with **zero knowledge of `Channel`**. |
| **`Checkpoint`** | Subordinate to 1 `Thread` (`control_plane` or `machine_local`) | **Disposable physical working-memory cache**: intra-turn crash-recovery snapshot (`ContinuableSnapshot` in PG or OAR session directory on `host_machine_id`). Across turns, replaceable via **best-effort projection** from `kaly_thread_events` (gracefully skipping or degrading trajectory parts that a target harness/provider cannot reconstruct, without ever limiting what `Thread` records). |

---

## 3. `Switchboard v1` Framework Architecture (`apps/kaly/server/src/kaly/switchboard/`)

### 3.1 Dependency Isolation Graph

```text
                    kaly.storage (SQLModel tables & DB primitives)
                                        ▲
                                        │
                       kaly.switchboard (Switchboard v1)
             ┌──────────────────────────┴──────────────────────────┐
             │  • Endpoint & Source Line Registry                  │
             │  • Priority × Timeline Inbox Scheduler (low/normal/high) │
             │  • SwitchboardEgressGate (@to:<source_id> / reply / DONE)│
             │  • SwitchboardWakeHook & SwitchboardReplySink Protocols  │
             └────────────▲───────────────────────────▲────────────┘
                          │                           │
            Plugs in as Consumer/Replier    Plugs in as Source/ReplySink
                          │                           │
                 kaly.loop (Thread)         kaly.channel_switchboard
             (Faithful Trajectory Loop;     (Adapts Channel memberships,
              zero Channel imports)          MessageRouter & ChannelMemberService)
```

### 3.2 `Switchboard v1` Data Storage Models (18 Tables Total in Kaly PG)

Replaces `kaly_inbox_deliveries` with three `Switchboard v1`-owned tables:

1. **`kaly_switchboard_endpoints` (`SwitchboardEndpoint`)**:
   - PK: `endpoint_id: str` (canonical `"<consumer_kind>:<consumer_id>"`, e.g. `"thread:th_019..."`).
   - Columns:
     - `namespace: str` (`TEXT NOT NULL DEFAULT 'default'`)
     - `resource_group_id: str` (`FK kaly_resource_groups.resource_group_id`, `NOT NULL`)
     - `consumer_kind: str` (`TEXT NOT NULL`; `"thread"` in v1)
     - `consumer_id: str` (`TEXT NOT NULL`)
     - `status: Literal["active", "retired"]` (`TEXT NOT NULL DEFAULT 'active'`)
     - `protocol_version: Literal["v1"]` (`TEXT NOT NULL DEFAULT 'v1'`)
     - `last_inbox_seq: int` (`BIGINT NOT NULL DEFAULT 0`, `CHECK >= 0`)
     - `max_consumed_inbox_seq: int` (`BIGINT NOT NULL DEFAULT 0`, `CHECK >= 0`)
     - `low_max_defer_seconds: int | None` (`INTEGER NULL`, `CHECK (low_max_defer_seconds IS NULL OR low_max_defer_seconds > 0)`)
     - `created_at: datetime`, `updated_at: datetime`, `retired_at: datetime | None`
   - Indexes: `ix_kaly_swep_rg_status (resource_group_id, status)`, `uq_kaly_swep_consumer (consumer_kind, consumer_id)`.

2. **`kaly_switchboard_sources` (`SwitchboardSource`)**:
   - Composite PK: `(endpoint_id, source_id)` (`endpoint_id FK kaly_switchboard_endpoints.endpoint_id ON DELETE CASCADE`).
   - Columns:
     - `source_id: str` (`TEXT NOT NULL`; e.g. `"direct:default"`, `"channel:ch_019..."`, `"backlog:audit"`)
     - `display_name: str | None` (`TEXT NULL`)
     - `writable: bool` (`BOOLEAN NOT NULL DEFAULT true`)
     - `coalesce_low: bool` (`BOOLEAN NOT NULL DEFAULT true`; `true` merges contiguous pending `low` items of this `source_id` in chronological order; `false` drains `LIMIT 1` per run for discrete ticket queues)
     - `sink_kind: str` (`TEXT NOT NULL DEFAULT 'direct'`; e.g. `"direct" | "channel"`)
     - `sink_config_json: dict[str, Any]` (`JSONB NOT NULL DEFAULT '{}'`)
     - `created_at: datetime`, `updated_at: datetime`

3. **`kaly_switchboard_inbox` (`SwitchboardInboxItem`)**:
   - PK: `inbox_id: str` (`new_id("inb")`).
   - Columns:
     - `endpoint_id: str` (`FK kaly_switchboard_endpoints.endpoint_id ON DELETE CASCADE`, `NOT NULL`)
     - `inbox_seq: int` (`BIGINT NOT NULL`, `CHECK (inbox_seq > 0)`)
     - `source_id: str` (`TEXT NOT NULL`)
     - `priority: SwitchboardPriority` (`Literal["low", "normal", "high"]`, `TEXT NOT NULL DEFAULT 'normal'`)
     - `arrived_at: datetime` (`TIMESTAMPTZ NOT NULL`)
     - `due_at: datetime | None` (`TIMESTAMPTZ NULL`; `arrived_at` for `high`/`normal`; `arrived_at + low_max_defer_seconds` or `NULL` for `low`)
     - `status: SwitchboardItemStatus` (`Literal["pending", "consumed", "withdrawn", "dropped"]`, `TEXT NOT NULL DEFAULT 'pending'`)
     - `idempotency_key: str | None` (`TEXT NULL`)
     - `external_message_id: str | None` (`TEXT NULL`)
     - `sender_label: str | None` (`TEXT NULL`)
     - `body_text: str` (`TEXT NOT NULL DEFAULT ''`)
     - `attachments_json: list[dict[str, Any]]` (`JSONB NOT NULL DEFAULT '[]'`)
     - `metadata_json: dict[str, Any]` (`JSONB NOT NULL DEFAULT '{}'`)
     - `sink_context_json: dict[str, Any]` (`JSONB NOT NULL DEFAULT '{}'`; opaque adapter state passed back to `SwitchboardReplySink`)
     - `drop_reason: str | None` (`TEXT NULL`)
     - `consumed_at: datetime | None` (`TIMESTAMPTZ NULL`)
   - Constraints & Indexes:
     - `uq_kaly_swinb_endpoint_seq`: `UNIQUE (endpoint_id, inbox_seq)`
     - `uq_kaly_swinb_endpoint_idem`: partial unique `(endpoint_id, idempotency_key) WHERE idempotency_key IS NOT NULL`
     - `ix_kaly_swinb_pending_src_seq`: `(endpoint_id, source_id, inbox_seq) WHERE status = 'pending'`
     - `ix_kaly_swinb_pending_due`: `(endpoint_id, due_at, inbox_seq) WHERE status = 'pending'`
     - `ix_kaly_swinb_ext_msg`: `(endpoint_id, external_message_id) WHERE external_message_id IS NOT NULL`

### 3.3 `Switchboard v1` `Priority × Timeline` Scheduling Laws

Every message enqueued on `endpoint_id` locks `SwitchboardEndpoint` (`endpoint.last_inbox_seq += 1`) and obeys four scheduling laws:

1. **Law 1 — Ground-Truth Event Timeline vs. Consumption Timeline**:
   - `inbox_seq` and `arrived_at` record when the event arrived at the Switchboard; `endpoint.max_consumed_inbox_seq` tracks the highest `inbox_seq` already delivered to the consumer.
   - Any item delivered with `item.inbox_seq < prior_max_consumed_inbox_seq` (due to cross-source priority preemption) is marked `deferred_out_of_order = True` with `prior_max_inbox_seq` so the consumer sees explicit `[at: <arrived_at> (DEFERRED: occurred before already-processed seq <= N)]` framing.
2. **Law 2 — Intra-`source_id` Strict Causal FIFO & Prefix Promotion**:
   - Within a single `source_id`, `inbox_seq ASC` order is never violated.
   - Selecting trigger item $m_k$ on `source_S` (whether `high` mid-run or `high`/`normal`/aged-`low` at a run boundary) automatically promotes and consumes all pending items on `source_S` with `inbox_seq <= m_k.inbox_seq` in ascending `inbox_seq` order.
3. **Law 3 — Three-Tier Valve & `due_at` Deadline Aging**:
   - **`high`**: `preempt_mid_run = True`, `due_at = arrived_at`. Triggers `SwitchboardWakeHook.on_schedule_changed(mode="immediate_or_steer")` (waking `idle` consumers immediately or steering `running` consumers at the next safe step boundary).
   - **`normal`**: `preempt_mid_run = False`, `due_at = arrived_at`. Triggers `SwitchboardWakeHook.on_schedule_changed(mode="immediate_run_boundary")` (waking `idle` consumers immediately; queuing without `"steer"` when `running`).
   - **`low`**: `preempt_mid_run = False`, `due_at = arrived_at + low_max_defer_seconds` (or `NULL` when `low_max_defer_seconds` is unset).
     - **While `now < due_at` (or `due_at IS NULL`) — `Tier B`**: never immediately wakes an `idle` consumer (arms `scheduled_wake_at = min(due_at)` when `due_at` is set). Drained post-run (or on explicit `poll`) **only when `Tier A` is empty**.
     - **Once `due_at IS NOT NULL AND now >= due_at` — Aging into `Tier A`**: automatically enters `Tier A` at run boundaries (and wakes `idle` consumers when `next_wake_at <= now`), competing fairly by `due_at ASC, inbox_seq ASC` against newly arriving `normal` messages without ever interrupting mid-run.
4. **Law 4 — Single-Source Run Focus & Fair Rotation**:
   - **Mid-run step boundary (`claim_mid_run_steer`)**: consumes only `source_id`s having pending `priority == "high"` items (plus each such source's causal prefix `inbox_seq <= max_high_seq`), ordered by `inbox_seq ASC`.
   - **Run boundary (`claim_next_run_batch`)**:
     - **Step A (`Tier A` — due work)**: among all `source_id`s with at least one pending item matching `priority IN ('high', 'normal') OR (due_at IS NOT NULL AND due_at <= now)`, picks **1 `source_id`** ordered by `(has_pending_high DESC, min_due_at ASC, min_inbox_seq ASC)` and consumes its pending prefix up to `max_due_inbox_seq(source_id)`.
     - **Step B (`Tier B` — undue `low` continuation, only when `Tier A` is empty and `allow_undue_low=True`)**: picks **1 `source_id`** with the oldest `min(inbox_seq) ASC`; consumes all currently pending contiguous `low` items on that `source_id` if `coalesce_low == True`, or strictly `LIMIT 1` oldest `low` item if `coalesce_low == False`.
     - After every single run, the consumer re-evaluates from **Step A** (up to `max_contiguous_runs_per_lease`, yielding cleanly for multi-endpoint worker fairness if more work remains).

### 3.4 `SwitchboardEgressGate` and Pluggable `SwitchboardReplySink` (`kaly/switchboard/v1/egress.py`)

- **4-state `SourceStreamFilter`**:
  - When an Endpoint has **1** writable `source_id` in `kaly_switchboard_sources`: plain-text output streams implicitly to that `source_id` once leading bytes cannot form `@to:` or `DONE`.
  - When an Endpoint has **0 or >= 2** writable `source_id`s: requires first-line `@to: <source_id>` (matching a writable `SwitchboardSource`), explicit `reply(source_id, content, attachments=...)`, or standalone `DONE`; unaddressed output enters `VIOLATION_HOLD` (`StagedDraft`), recoverable without rewrite via `deliver_draft(draft_id, source_id)`.
- **`SwitchboardReplySink` Protocol**:
  - `on_delta(endpoint_id, source, *, stream_id, part_index, kind: "text_delta" | "reset" | "abort", text?, reason?) -> Awaitable[bool]`
  - `on_reply(session, endpoint_id, source, *, stream_id, content, sink_context, idempotency_key?, metadata?, now?) -> Awaitable[SwitchboardReplyReceipt]`
  - Built-in sinks in v1:
    1. **`DirectSwitchboardSink` (`sink_kind="direct"`)**: emits `switchboard_delta` / `switchboard_reply` notifications onto Control Plane `WS /v3/stream` and `ActorCallbackSink` with zero `Channel` involvement.
    2. **`ChannelSwitchboardSink` (`sink_kind="channel"`)**: bridges to `publish_channel_delta` and `ChannelMemberService.send_message` (see §5).

---

## 4. `Thread` Plugging Into `Switchboard v1` and Faithful Agent Trajectory Ledger

### 4.1 Pure `Thread` Loop & Slimmed Core Tool Surface (`apps/kaly/server/src/kaly/loop/`)

- **Zero `Channel` dependency**: `ThreadLoopRunner`, `OarTurnDriver`, `checkpoint.py`, and `tools.py` interact solely with `SwitchboardService` (`endpoint_id = f"thread:{thread_id}"`) and `SwitchboardEgressGate`.
- **Core `Thread` tools**:
  - `reply(source_id, content, attachments=[])`, `deliver_draft(draft_id, source_id)`, `discard_draft(draft_id)`, `list_sources()` (backed by `Switchboard v1`);
  - `list_attached_machines()`, `machine_*`, and optional `upload_artifact` / `download_artifact`.
  - Built-in `Channel`-coupled query tools (`list_joined_channels`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`) are removed from the `Thread` kernel.

### 4.2 Faithful Agent Trajectory Ledger (`kaly_thread_events`)

`kaly_thread_events` is upgraded from a sparse milestone + `transcript_input/output` log into the **authoritative, lossless, append-only execution trajectory of the `Thread`** across both `pydantic_ai` and `oar` harnesses:

| Trajectory Phase | `event_type` | Recorded `payload_json` Contract |
| --- | --- | --- |
| **Inbound Delivery** | `input_ingested` | `{turn_id, phase: "turn_start" \| "mid_run_steer", source_id, items: [{inbox_id, inbox_seq, arrived_at, deferred_out_of_order, prior_max_inbox_seq, priority, external_message_id, sender, text, attachments, metadata}], rendered_text}` |
| **System / Env Context** | `context_injected` | `{turn_id, kind: "recovery_notice" \| "machine_state_update" \| "egress_recovery_prompt" \| "context_rebuilt_notice", text, details}` |
| **Model Reasoning & Generation** | `assistant_step` | `{turn_id, step, harness_type: "pydantic_ai" \| "oar", provider_family?, model?, thinking: str \| None, thought_signature: str \| None, text: str \| None, tool_calls: [{tool_call_id, tool_name, args, thought_signature?}], finish_reason, usage}` — persisted on **every** model step (including intermediate text/thinking before tool calls, and accumulated OAR `thinking_delta` / `text_delta` segments). |
| **Tool Dispatch** | `tool_call` | `{turn_id, step?, tool_call_id, tool_name, args, origin: "builtin" \| "runtime_mcp" \| "ext_mcp" \| "oar_native"}` |
| **Tool Outcome** | `tool_result` | `{turn_id, step?, tool_call_id, tool_name, status: "completed" \| "failed" \| "policy_denied" \| "cancelled" \| "interrupted", output: Any, artifact_id: str \| None, truncated: bool}` — records full tool outputs and policy/cancel outcomes (spilling outputs above `settings.trajectory_inline_max_bytes`, e.g. `256 KiB`, to `ArtifactStore` when available while keeping an inline preview + SHA-256 digest). |
| **Egress Gate & Replies** | `egress_held`<br/>`reply_committed`<br/>`turn_silent_done` | `egress_held`: `{turn_id, draft_id, reason, held_text}`;<br/>`reply_committed`: `{turn_id, source_id, method: "stream" \| "reply_tool" \| "deliver_draft", text, attachments, external_message_id?, receipt}`;<br/>`turn_silent_done`: `{turn_id, step}`. |
| **Lifecycle & Control** | `turn_started`, `turn_completed`, `turn_failed`, `cancelled`, `worker_draining`, `worker_lease_expired`, `loop_detected`, `machine_lost`, `context_compacted`, `context_rebuilt`, `harness_switched` | Full control, error, usage, and checkpoint transition facts under monotonic `(thread_id, seq)`. |

### 4.3 Pragmatic Best-Effort `Checkpoint` Rebuild (`rebuild_context_from_thread`)

Recording fidelity and rebuild projection are explicitly decoupled:

- **Write-time rule**: `ThreadLoopRunner` and `OarTurnDriver` always write the full trajectory above without filtering for cross-provider or cross-harness Lowest Common Denominator constraints.
- **Rebuild-time rule (`rebuild_context_from_thread`)**:
  - Scans `kaly_thread_events` ordered by `seq ASC` and constructs the richest **valid** baseline `Checkpoint` accepted by the target `(harness_type, provider_family)`:
    - Reconstructs `input_ingested`, compatible `assistant_step` + paired `tool_result` sequences (within the recent verbatim window), and `reply_committed` messages;
    - **Gracefully ignores or degrades** any trajectory entries that cannot be cleanly reconstructed on the target runtime—such as foreign-provider `thought_signature` / incompatible `thinking` blocks, unpaired or internal `oar_native` sub-steps during an `oar -> pydantic_ai` switch, internal `egress_held` retry loops, or oversized historical `tool_result` blobs—and appends an honest `context_injected(kind="context_rebuilt_notice")` (`[system:context_rebuilt]`) summarizing what was omitted or compacted.

---

## 5. `Channel` Plugging Into `Switchboard v1` (`apps/kaly/server/src/kaly/channel_switchboard.py`)

`Channel` connects to `Switchboard v1` strictly as an external adapter without touching `kaly/loop/`:

1. **Membership <-> `SwitchboardSource` Synchronization**:
   - Upserting a `kaly_channel_members` row whose `(actor_kind, actor_id)` corresponds to a registered `SwitchboardEndpoint` (in v1: `actor_kind == "thread"` -> `endpoint_id = f"thread:{actor_id}"`) binds `source_id = f"channel:{channel_id}"` on `Switchboard v1` (`writable = role in ("member", "moderator")`, `coalesce_low = True`, `sink_kind = "channel"`, `sink_config_json = {"channel_id": channel_id}`).
   - `DELETE /v3/channels/{id}/members` or `POST /v3/channels/{id}/archive` unbinds (or sets `writable = False` on) `source_id = f"channel:{channel_id}"` and withdraws/drops unconsumed pending items if configured.
2. **Inbound `Channel -> Switchboard v1` Mapping**:
   - `kaly_channel_members` carries adapter settings `wake_priority: Literal["normal", "high"] = "normal"` and `ambient_delivery: Literal["context_on_wake", "low", "none"] = "context_on_wake"`.
   - `POST /v3/member/channels/{id}/messages` accepts optional `priority_hint: Literal["low", "normal", "high"] | None = None` (bounded by sender role and target member `wake_priority`).
   - On `MessageRouter.deliver`:
     - If the target endpoint is in `woken_members`: `ChannelSwitchboardAdapter` optionally prepends any unread room messages (`seq > member.last_consumed_seq` when `ambient_delivery == "context_on_wake"`) as chronological `low` items on `source_id = f"channel:{channel_id}"` followed by the waking message at `effective_priority` (`"normal"` or `"high"`), advancing `member.last_consumed_seq` on the `Channel` side (Law 2 consumes the whole chronological prefix together!).
     - Else if `ambient_delivery == "low"`: enqueues the message into `Switchboard v1` with `priority = "low"` and advances `member.last_consumed_seq`.
3. **Outbound `ChannelSwitchboardSink` (`Switchboard v1 -> Channel`)**:
   - `on_delta`: calls `publish_channel_delta(channel_id=cid, stream_id=stream_id, ...)`.
   - `on_reply`: derives `min_hop_count = trigger_hop + 1` and user-only `reply_to = trigger_message_id` from `sink_context_json`, commits via `ChannelMemberService.send_message`, and returns `SwitchboardReplyReceipt(external_message_id=msg.message_id, details={"channel_seq": msg.seq, "woken_members": ..., "blocked_members": ...})`.

---

## 6. API Surface Summary (`Switchboard v1`, `Thread`, and `Channel`)

| Plane & Endpoint | Contract |
| --- | --- |
| **Control Plane — `Switchboard v1`**<br/>`GET /v3/switchboard/endpoints/{endpoint_id}`<br/>`PATCH /v3/switchboard/endpoints/{endpoint_id}` | Inspects or updates `Switchboard v1` endpoint settings (`low_max_defer_seconds`, `last_inbox_seq`, `max_consumed_inbox_seq`, bound `sources`). |
| `POST /v3/switchboard/endpoints/{endpoint_id}/sources`<br/>`DELETE /v3/switchboard/endpoints/{endpoint_id}/sources?source_id=...` | Binds, updates (`writable`, `coalesce_low`, `display_name`), or unbinds a `source_id` line on `Switchboard v1` (usable directly without any `Channel`; query-param `source_id` safely supports colons/slashes). |
| `POST /v3/switchboard/endpoints/{endpoint_id}/inbox` | Enqueues a message onto `source_id` with `priority: "low" \| "normal" \| "high" = "normal"`, `content`, `sender?`, `idempotency_key?`, `external_message_id?`, `metadata?`; returns `{inbox_id, inbox_seq, due_at, status}`. (Convenience alias `POST /v3/threads/{thread_id}/inbox` targets `endpoint_id="thread:{thread_id}"`.) |
| `POST /v3/switchboard/endpoints/{endpoint_id}/poll` | Explicitly wakes an `idle` endpoint to drain pending `Tier B` (`low`) items (convenience alias `POST /v3/threads/{thread_id}/poll`). |
| `POST /v3/switchboard/endpoints/{endpoint_id}/withdraw` | Marks pending `kaly_switchboard_inbox` items matching `{"inbox_id": str}` or `{"external_message_id": str}` as `withdrawn` (backing `POST /v3/threads/{thread_id}/withdraw`). |
| **Control Plane — `Thread` Trajectory**<br/>`GET /v3/threads/{thread_id}/events` | Returns the faithful `kaly_thread_events` trajectory stream (`input_ingested`, `context_injected`, `assistant_step`, `tool_call`, `tool_result`, `egress_held`, `reply_committed`, `turn_silent_done`, and lifecycle events), filterable by `event_types` and `turn_id`. |
| **Control Plane / Member Plane — `Channel`**<br/>`POST /v3/channels/{channel_id}/members`<br/>`POST /v3/member/channels/{channel_id}/messages` | Adds `wake_priority` (`"normal" \| "high"`) and `ambient_delivery` (`"context_on_wake" \| "low" \| "none"`) on Switchboard-backed channel members, and optional `priority_hint` on member message commits. |
