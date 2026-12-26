# Kaly Runtime Design 03: `Switchboard v1` (`SwitchboardEgressGate`), `Channel <-> Switchboard` Adapter, and Orthogonal Homogeneous `Channel` Bus

Back to Kaly Overview: [README.md](./README.md) | Core Concepts: [concepts.md](./concepts.md) | Global Decision Log: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-3 / LD-5 / LD-10 / LD-11**)

---

## 1. `Switchboard v1` Outbound Gate (`SwitchboardEgressGate`) and Dual-Track `source_id` Output (LD-3)

### 1.1 Why `Switchboard v1` Mediates Between `Thread` and Downstream Sinks (`Direct` & `Channel`)

- **Do not couple `Thread` directly to `Channel`**: A `Thread` should see only named `source_id` lines sending messages into its `Switchboard v1` inbox and receive replies back on those `source_id` lines—whether a `source_id` is backed by a multi-party `Channel`, a direct Control Plane caller, or a scheduled task.
- **Do not embed LLM self-correction in Pub/Sub or `Channel` routers**: Downstream sinks enforce cold contracts; any unaddressed or unauthorized draft must be intercepted before leaving `SwitchboardEgressGate`.
- **Do not hardwire egress inside Pydantic AI**: External coding-agent harnesses running via OAR inside a `Machine` share the exact same `SwitchboardEgressGate` rules.

```mermaid
flowchart TB
    DirectSink["DirectSwitchboardSink (sink_kind='direct')<br/>(Control Plane WS /v3/stream + ActorCallbackSink)"]
    ChSink["ChannelSwitchboardSink (sink_kind='channel')<br/>-> ChannelMemberService + 3-Stage MessageRouter<br/>(Encapsulates to/reply_to, hop_count, and credits)"]
    subgraph SW["Switchboard v1 (kaly.switchboard · Zero Thread or Channel Imports)"]
        Gate["SwitchboardEgressGate (Shared Across All Harnesses)<br/>Path 1: Synchronous Tool/MCP Interception (reply / deliver_draft)<br/>Path 2: 4-State First-Line SourceStreamFilter (@to: <source_id> / DONE)"]
    end
    subgraph Runtime["Thread Runtime (Holds Lease, Faithful Trajectory & Retry Budget)"]
        PA["Pydantic AI Harness<br/>Native Toolset + Text Stream"]
        EXT["External Harness (OAR / Claude / Codex...)<br/>/mcp/runtime + Record Stream"]
        PA --> Gate
        EXT --> Gate
    end
    Gate -- "Authorized writable source_id" --> DirectSink
    Gate -- "Authorized writable source_id='channel:<cid>'" --> ChSink
```

### 1.2 Dual-Track `source_id` Output and `Channel` Envelope Separation

Inside a `Thread`, inbound messages from `Switchboard v1` render with a pure source/timeline header (`[source: <source_id> | seq: <inbox_seq> | at: <arrived_at> | from: <sender> | priority: <priority>]`, adding `DEFERRED` notice when ingested out-of-order across sources). Outbound replies target any writable `source_id` bound in `kaly_switchboard_sources`:

| Output Mechanism | Responsibility | Typical Scenarios |
| --- | --- | --- |
| **Direct plain-text output** (primary path) | **Primary response** at the end of a run; body remains 100% native Markdown. Starts with `@to: <source_id>` to target any writable bound `source_id` (implicitly defaulting to the sole writable `source_id` **only** when the Endpoint has exactly 1 writable `SwitchboardSource`; multi-source Endpoints have no implicit default and must emit `@to: <source_id>` or `DONE`), or outputs `DONE` alone to end silently | Standard Q&A, single-source direct tasks, long-form analysis and code output, default root text streams of external harnesses |
| **`reply(source_id, content, attachments?)` tool** (auxiliary / multi-source path) | **Mid-run communication**, **posting to multiple writable `source_id`s in a single run**, or **attaching managed artifacts** | Sending a progress update before a long-running tool call, replying across multiple sources, or attaching artifacts |

Meanwhile, on the `Channel` side (`kaly_channel_messages`), every committed `ChannelMessage` remains completely homogeneous and Member-pure:

```json
{
  "message_id": "msg_019...",
  "channel_id": "ch_019...",
  "seq": 42,
  "idempotency_key": "idem_...",
  "from": { "kind": "user | thread | bot | workflow | ...", "id": "u_123", "display_name": "Alice" },
  "to": ["thread:th_019...", "bot:reviewer"],
  "reply_to": "msg_019...",
  "stream_id": "str_019...",
  "hop_count": 1,
  "woken_members": ["thread:th_019...", "bot:reviewer"],
  "content": { "text": "...", "attachments": [] },
  "metadata": {},
  "created_at": "2026-12-18T08:00:00+00:00"
}
```

- **Deduplication rule**: If the full reply has already been sent via `reply(...)` during the run, outputting `DONE` at run end is silently consumed by `SwitchboardEgressGate` (recorded as `turn_silent_done` in `kaly_thread_events`) and emits nothing downstream.
- **Channel adapter encapsulation (`ChannelSwitchboardSink`)**: When `source_id == "channel:<cid>"`, `ChannelSwitchboardSink` reads the active run's ingested `sink_context_json` for that `source_id` to derive `min_hop_count = max_trigger_hop + 1` and auto-populates `reply_to = trigger_message_id` **only** when `trigger_from_kind == "user"`, keeping `Channel` routing rules 100% outside `Thread` and `Switchboard v1` core.

### 1.3 Dual-Path Integration and the 4-State First-Line `SourceStreamFilter`

1. **Path 1: Synchronous Tool/MCP Interception (`reply` / `deliver_draft`)**
   - Invoked via Native Toolset (`pydantic-ai`) or Worker's `/mcp/runtime` Server over `TransportTunnel` (`oar`).
   - If `source_id` is unbound or `writable == false` in `kaly_switchboard_sources`, `SwitchboardEgressGate` rejects fail-closed with `403 source_not_bound` / `403 source_write_forbidden`, letting the model self-correct within the current run.
2. **Path 2: 4-State First-Line Buffered Stream Filter (Direct Plain-Text Output)**
   - Native `ThinkingPart` / `thinking_delta` blocks bypass this filter (streamed to private `Thread` observers and persisted faithfully in `assistant_step`).
   - Every `text_delta` passes through `SourceStreamFilter`:

```text
[State 1: HEADER_BUFFERING]
  Buffer initial text_delta chunks (skip leading whitespace; buffer up to 128 bytes or until first '\n')
  Do not push deltas to any SwitchboardReplySink during this phase
    │
    ├─ Exact match for `DONE` (trailing whitespace only)
    │    └─> [State 3: SILENT_SUPPRESS]
    │          Emit no reply to any sink (if non-empty body unexpectedly follows, enter VIOLATION_HOLD)
    │
    ├─ Matches `@to: <source_id>` AND `<source_id>` is a writable bound SwitchboardSource
    │    └─> [State 2: STREAMING_AUTHORIZED(source_id)]
    │          Strip the first-line `@to:` header
    │          Stream subsequent body deltas immediately via SwitchboardReplySink.on_delta(source_id, ...)
    │
    ├─ No `@to:` prefix AND Endpoint has a SOLE writable SwitchboardSource (`default_source_id`)
    │    └─> [State 2: STREAMING_AUTHORIZED(default_source_id)]
    │          Immediately flush buffered body text and stream to `default_source_id`
    │
    └─ Explicit invalid/read-only `@to:` target OR no `default_source_id` (0 or >=2 writable sources)
         └─> [State 4: VIOLATION_HOLD]
               Suppress sink delta streaming (zero cross-source leakage), record `egress_held` in kaly_thread_events,
               stage the full body as `StagedDraft(draft_id)`, and trigger private turn-end recovery
```

3. **`deliver_draft` Zero-Rewrite Recovery**:
   - Within a bounded retry budget (e.g., max 2), the Thread Runtime runs a private corrective step (recording `context_injected(kind="egress_recovery_prompt")`) where the model calls `deliver_draft(draft_id, source_id)` to bind a writable `source_id` without rewriting its draft, or calls `discard_draft(draft_id)` / `DONE`. Exhausting retries terminates the run as `turn_failed(reason="egress_protocol_violation")`.

### 1.4 Uniform Multi-Source Addressing

- **Single-writable-source Endpoints**: Plain-text output omitting `@to:` binds automatically to the sole writable `source_id` (`0ms` TTFT once leading bytes cannot form `@to:` or `DONE`).
- **Multi-source Endpoints (`>= 2` writable `source_id`s)**: `default_source_id` is `None`; the `Thread` inspects bound lines via `list_sources()` and must explicitly emit `@to: <source_id>`, `DONE`, or `reply(source_id="...", content=...)`.

---

## 2. Three-Layer Record Decoupling: Faithful `Thread` Trajectory vs. `Switchboard v1` Queue vs. Homogeneous `Channel` Bus

| Dimension | Faithful `Thread` Trajectory (`kaly_thread_events`) | `Switchboard v1` Queue (`kaly_switchboard_inbox`) | Pure Homogeneous `Channel` Bus (`kaly_channel_messages`) |
| --- | --- | --- | --- |
| **Ownership** | 1:1 owned by a single `Thread` | 1:1 owned by a `SwitchboardEndpoint` (`0..K` isolated `source_id` lines) | Owned by a single `ResourceGroup`; joined `M:N` by external/internal members |
| **Carried Payload** | Complete faithful trajectory: `input_ingested`, `context_injected`, `assistant_step` (`thinking`, `thought_signature`, `text`, `tool_calls`, `usage`), `tool_call`, full `tool_result` (`output` / `artifact_id`), `egress_held`, `reply_committed`, `turn_silent_done`, and control facts | Self-contained `Priority × Timeline` items (`inbox_seq`, `source_id`, `priority: low \| normal \| high`, `arrived_at`, `due_at`, `body_text`, `attachments_json`, opaque `sink_context_json`) | Immutable Member-pure `MessageEnvelope` (`from`, `to`, `reply_to`, `stream_id`, `hop_count`, `woken_members`, `content`, `metadata`) |
| **Isolation Boundary** | Private white-box execution record of 1 agent (`WS /v3/stream` Control Plane only; never leaked to `WS /v3/member/stream` or peer agents) | Decouples producers (`Direct` / `Channel`) from consumers (`Thread`); enforces causal prefix promotion, deadline aging, and `DEFERRED` framing | Shared multi-party collaborative room timeline + zero-delay parallel Member WS & signed webhooks |

---

## 3. Dataflow Pattern: Write-Ahead Durable Log + Live Fan-Out

### 3.1 Why Not Use a "Mandatory Always-On Background Pub/Sub History Collector"

If a long-lived background subscriber listens to ephemeral Pub/Sub and writes into a history database, any consumer restart, backlog, or disconnect causes silent history loss or permanent divergence from runtime `Checkpoint` state. Kaly adopts **Write-Ahead Durable Log + Live Fan-Out**:

```mermaid
flowchart LR
    Host["Host Control Plane & External Members<br/>(/v3/*, /v3/member/*, WS /v3/member/stream)"] -- "HTTP Control & Member API + WS publish_delta" --> GW["kaly-gateway<br/>(Stateless - N Replicas)"]
    GW -- "Transactional write: messages / switchboard_inbox / callbacks / signals<br/>Read durable history by after_seq" --> DB[("Kaly PostgreSQL (18 Tables)<br/>channel_messages (to/woken GIN, reply_to)<br/>switchboard_endpoints/sources/inbox · member_callback_deliveries<br/>thread_events (faithful trajectory)")]
    DB -- "SKIP LOCKED claim<br/>Threads + MemberCallbackWorker" --> WK["kaly-worker<br/>(Loop & Callback Worker Pool - M Replicas)<br/>Pydantic AI / OAR · Switchboard v1 · MemberCallbackWorker"]
    WK -- "Milestones / trajectory / Checkpoint / Messages / Callback status" --> DB
    WK -- "Coalesced Ephemeral Deltas<br/>+ Committed Seq notifications" --> LivePubSub["Redis Pub/Sub<br/>(channel stream, wake, member_callbacks:wake,<br/>thread & member control topics)"]
    GW -- "Wake / Callback Wake / Steer / Cancel / Membership nudges" --> LivePubSub
    LivePubSub -- "Live Fan-Out & Membership Events" --> GW
    LivePubSub -- "Control & Callback Wake nudges" --> WK
    GW -- "WS /v3/stream & Full-Duplex WS /v3/member/stream" --> Edge["Host Edge WS Gateway / External SDK Clients<br/>(Instant live view; catch up via after_seq / 'unread')"]
    WK -- "Zero-Delay Signed HTTP POST<br/>(X-Kaly-Message-Id + X-Kaly-Signature)" --> Hooks["External Member Webhooks<br/>(Client message_id dedup with WS)"]
    DB -. "Optional: async catch-up by seq cursor" .-> Proj["Audit / Billing / External Trace Projection"]
```

### 3.2 Exact Responsibilities of the Two Reader Roles

1. **Ephemeral Real-Time Consumers for Frontends / External Members (Ephemeral Observer)**: Subscribe via Control Plane `WS /v3/stream` or full-duplex Member Plane `WS /v3/member/stream` (**LD-1**). The server streams `replay_event` frames from DB for `seq > after_seq` (with `"unread"` resolving to `last_consumed_seq` on Member Plane) up to `replay_end`, then transitions into `live_event` (advancing the cursor), `ephemeral_delta` (keyed by `(from, stream_id, part_index)` with `kind: text_delta | reset | abort`; does not consume `seq`, not backfilled after disconnect), and Control-Plane-only `execution_step` (never emitted on `WS /v3/member/stream`). Slow subscribers are actively disconnected via `slow_subscription` / `4008 slow_consumer` and automatically converge on reconnect using their latest `seq`.
2. **Always-On Background Components (running inside `kaly-worker`, backed by PostgreSQL durable logs)**:
   - **Loop Worker Pool**: Consumes PostgreSQL `has_pending_work` / `kaly_switchboard_inbox` (`Priority × Timeline` queue; Redis `kaly:wake` nudges reduce latency; DB fallback and `next_wake_at` polling guarantee zero loss);
   - **`MemberCallbackWorker`**: Consumes PostgreSQL `kaly_member_callback_deliveries` via `FOR UPDATE SKIP LOCKED` (Redis `kaly:member_callbacks:wake` nudges provide zero-delay wake; DB fallback guarantees zero loss) and delivers signed HTTP webhooks;
   - **Lease Reaper & GC Loop**: Sweeps expired leases and reclaims retired resources based on DB state;
   - **Optional Async Projector**: Asynchronously syncs aggregated metrics externally by durable `seq` cursor, catching up with zero data loss across restarts.

---

## 4. Orthogonal `M:N Channel <-> Thread` Topologies and Unified Membership Routing

Following [concepts.md](./concepts.md) §1–3, **`Channel` and `Thread` are completely orthogonal (`M:N`)** under a single `namespace` isolation boundary (symmetric with `Thread <-> Machine`). Every topology is expressed cleanly with zero special `kind`, zero `message_kind`, and zero cross-group permission flags:

```mermaid
flowchart LR
    subgraph NS["Same Namespace (Sole Isolation Boundary)"]
        subgraph T1["Topology 1: 1:1 Human-Agent Chat"]
            U1["user:alice (member)"] --> C1["Channel C1"]
            C1 --> TA["Thread A (member, auto_wake=true)"]
        end

        subgraph T2["Topology 2: Multi-Agent Room + Pairwise Subagent Channel"]
            U2["user:bob (member)"] --> C2["Room C2 (targeted)"]
            C2 --> TM["Thread Main (member, auto_wake=true)"]
            C2 --> TR["Thread Reviewer (member, auto_wake=true)"]
            C2 --> BOT["bot:ci (member, auto_wake=true)"]
            TM -- "reply(source_id='channel:C_sub')" --> CSub["Pairwise Channel C_sub"]
            CSub --> TS["Subagent Thread S (member, auto_wake=true)"]
        end

        subgraph T3["Topology 3: Cross-RG Resident Thread Joining Multiple Channels"]
            C3["RG-1 Channel C3"] --> TRes["RG-2 Resident Thread (member on C3 & C4)"]
            C4["RG-3 Channel C4"] --> TRes
        end
    end
```

### 4.1 Pure Homogeneous `Channel`s and Pure Structured `to` + `reply_to` Addressing

- **Zero built-in system members**: Creating a `Channel` never auto-inserts hidden `system` or `user` rows. Every writer — humans (`user`), internal Agent `Thread`s (`thread`), external `bot`s, and `workflow`s — must appear explicitly in `kaly_channel_members` with `role IN ('member', 'moderator')`.
- **Single unified write gate (`ChannelMemberService`)**: External HTTP `POST /v3/member/channels/{id}/messages` and internal `Thread` `SwitchboardEgressGate` -> `ChannelSwitchboardSink` execute the exact same domain pipeline in `ChannelMemberService` -> `MessageRouter.deliver`:
  - `member` or `moderator`: allowed to write;
  - `observer`: rejected fail-closed with **`403 channel_write_forbidden`**;
  - non-member: rejected fail-closed with **`403 channel_access_forbidden`** (or `403 channel_write_forbidden` in low-level `MessageRouter.deliver`);
  - archived channel or retired owner RG: rejected with **`409 channel_retired`**.
- **Pure structured `to` + same-channel `reply_to` (zero Markdown `@` scanning)**:
  - `MessageRouter.deliver` performs **zero regex scanning on `body_text`** (`@foo` in code blocks, emails, or Markdown prose never triggers unintended wakes).
  - Callers explicitly pass structured canonical recipients `to: list[str]` (`"<actor_kind>:<actor_id>"`), validated against active `kaly_channel_members` on `channel_id` (`400 invalid_recipient` otherwise), and optional same-channel `reply_to: str` (`message_id` validated to belong to `channel_id`, `400 invalid_reply_target` otherwise).
  - Persisted columns `to_members: TEXT[]` (GIN `ix_kaly_cmsg_to`), `reply_to` (partial `ix_kaly_cmsg_channel_reply_to`), and `woken_members: TEXT[]` (GIN `ix_kaly_cmsg_woken_members`) serve Member Plane `woken_only=true` filtering (`woken_members @> ARRAY[:me]`) and Control Plane `target_member` audit queries (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`).

### 4.2 Unified `kaly_channel_members` Schema and Three-Stage `MessageRouter` Dispatch

`kaly_channel_members(channel_id, actor_kind, actor_id, thread_id, role, auto_wake, last_consumed_seq)` is the single authoritative table governing membership, write authorization, wake eligibility, and per-member catch-up watermarks:

- **Three roles only**: `member`, `moderator`, `observer`.
- **Referential integrity & constraints**:
  - `thread_id` FK (`REFERENCES kaly_threads(thread_id) ON DELETE CASCADE`) is populated strictly when `actor_kind = 'thread'` (`CHECK ((actor_kind = 'thread' AND thread_id IS NOT NULL AND thread_id = actor_id) OR (actor_kind <> 'thread' AND thread_id IS NULL))`).
  - `auto_wake: bool` defaults to `false` for `actor_kind == 'user'` or `role == 'observer'`, and `true` for non-`"user"` writable members (`thread`, `bot`, `workflow`, etc. with `role IN ('member', 'moderator')`), governed by `CHECK (NOT auto_wake OR role IN ('member', 'moderator'))`.
  - `last_consumed_seq` advances monotonically for any member via `GREATEST(last_consumed_seq, LEAST(:seq, channel.last_seq))` (never advancing past `channel.last_seq`).
- **Three-stage `MessageRouter.deliver(session, payload)`**:
  1. **Stage 1 — Write Gate, Structured Addressing Validation, and Causal `hop_count` Derivation**:
     - Captures `prev_channel_updated_at = channel.updated_at` while locking `Channel` for `seq` allocation (`409 channel_retired` if archived; idempotent early return on existing `idempotency_key`).
     - Validates active writable sender membership, deduplicates and validates canonical `to` members (`400 invalid_recipient`), and verifies optional `reply_to` belongs to the same `channel_id` (`400 invalid_reply_target`).
     - Derives `hop_count`: `0` when `from.kind == "user"`; otherwise `max(parent.hop_count + 1 if reply_to else 0, payload.min_hop_count, max_unacked_wake_hop + 1 if unacked wakes exist else 0)`. Proactive un-woken external posts with `reply_to = None` evaluate to `hop_count = 0`.
  2. **Stage 2 — Attention Routing & Anti-Loop Gate (`woken_members`)**:
     - Eligible wake candidates are active `kaly_channel_members` rows (filtering out archived `Thread`s) with `role IN ('member', 'moderator')`, `auto_wake = true`, and `compact != sender_compact` (no self-echo):
       - **`targeted` (default)**: If `to` is non-empty -> eligible members in `to`; else if `reply_to` resolves to `parent_msg` -> `[parent_compact]` if eligible; else if `hop_count == 0` and canonical `channel.default_responder` is eligible -> `[channel.default_responder]` (allowing both human users and proactive `hop_count == 0` external workflows to reach the default responder without knowing internal `thread_id`s); else `[]`.
       - **`moderator`**: All eligible `moderator`-role members plus any eligible explicit targets (`to` if non-empty, else `[parent_compact]` when `reply_to` is present).
       - **`broadcast`**: All eligible members (recommended with `auto_wake_credits` cap).
     - Applies causal `hop_count >= max_wake_hops` chain cap, quiet-channel cooldown credit recharge (`auto_wake_idle_reset_seconds`), and per-target `ResourceGroup` credit deduction (see §5).
  3. **Stage 3 — Persist `ChannelMessage` and Zero-Delay Parallel Transport Enqueue**:
     - Persists `ChannelMessage(to_members, reply_to, stream_id, hop_count, woken_members)` and queues the `live_event` frame on `channel_stream_key(channel_id)`.
     - Delegates Switchboard-backed member deliveries (`actor_kind == "thread"`) to `ChannelSwitchboardAdapter`:
       - When `"thread:<tid>" in woken_members`: if `member.ambient_delivery == "context_on_wake"`, prepends any unread intervening `ChannelMessage`s (`seq > member.last_consumed_seq`) as chronological `low` items on `source_id = "channel:<channel_id>"`, enqueues the waking message at `effective_priority` (`"normal"` or `"high"`, derived from optional sender `priority_hint` bounded by sender role and `member.wake_priority`), and advances `member.last_consumed_seq` (Law 2 consumes the entire causal prefix together!);
       - Else if `member.ambient_delivery == "low"`: enqueues the message onto `Switchboard v1` (`source_id = "channel:<channel_id>"`, `priority = "low"`) and advances `member.last_consumed_seq`;
       - Else (`ambient_delivery == "none"` or non-woken `context_on_wake`): incurs zero wake and zero LLM cost.
     - For non-self non-`thread` members of `channel_id` with matching `kaly_member_callbacks` (`channel_ids IS NULL OR channel_id = ANY(channel_ids)`): inserts `MemberCallbackDelivery(trigger="wake")` when `mode == "wake"` and `compact in woken_members`, or `trigger="message"` when `mode == "all"`, and queues an immediate post-commit `MEMBER_CALLBACK_WAKE_CHANNEL` nudge.

### 4.3 Cross-`ResourceGroup` Membership and Independent Lifecycle

- **`namespace` is the sole isolation boundary**: Any active `Thread` may join any active `Channel` in the same `namespace` (`POST /v3/channels/{id}/members` or `POST /v3/threads` `channel_memberships`), regardless of whether their owner `ResourceGroup`s match. Cross-`namespace` attempts fail closed with **`403 cross_namespace_forbidden`**.
- **Zero lifecycle coupling across groups or primitives**:
  - Archiving a `Channel` (or retiring its owner `ResourceGroup`) seals writes on that `Channel` and detaches its `Thread` memberships **without archiving participating `Thread`s**;
  - Archiving a `Thread` (or retiring its owner `ResourceGroup`) deletes that `Thread`'s membership rows **without archiving peer `Channel`s** and without scanning or mutating `kaly_channels.default_responder` on peer channels (archived defaults are filtered out at routing time; explicit `remove_channel_member` and `upsert_channel_member` demotion to `observer` / `auto_wake=false` clear `default_responder` on that `Channel`);
  - No synthetic cross-channel outbound mirror rows are needed because each `Thread`'s own `kaly_thread_events` faithful trajectory (`input_ingested` / `reply_committed` / `assistant_step` / `tool_*`) already preserves its complete multi-source timeline.

---

## 5. Minimalist, Optional Anti-Loop Strategy for Multi-Agent Collaboration (LD-11)

Kaly uses **"soft prompt conventions + 3-stage routing rules + causal `hop_count` chain cap as the primary defense, backed by an optional/disableable single energy-bucket hard cap with quiet-channel cooldown recharge + an independent emergency manual kill switch"**:

### 5.1 Primary Defense (Enabled by Default, Zero False Positives)

1. **Soft prompt rule**: System prompts instruct agents to emit `DONE` and terminate silently upon receiving polite acknowledgments or pure confirmations from a non-human sender (`from.kind != "user"`).
2. **Routing rule 1 (No self-echo)**: `MessageRouter` hard-filters `compact != sender_compact`, ensuring an actor posting to a channel never wakes itself.
3. **Routing rule 2 (Targeted wake + per-member `auto_wake`)**: `Channel` defaults to `targeted` (requiring explicit `to`, `reply_to`, or proactive `hop_count == 0` fallback to canonical `default_responder`), and individual memberships can opt out silently via `auto_wake = false` while retaining full read/write participation.
4. **Routing rule 3 (Causal `hop_count` chain cap)**: Whenever derived `hop_count >= settings.max_wake_hops` (default `16`), all wake candidates are blocked with `reason="max_wake_hops_exceeded"` while still committing the message durably.

### 5.2 Optional Energy-Bucket Hard Cap (`blocked_members` + Sender `auto_wake_blocked`)

Three minimalist columns are maintained on `kaly_resource_groups`:
- `auto_wake_credit_limit: int | null`: Configured maximum automatic wake credits per human interaction or quiet-channel incident (e.g., `20`); **setting `NULL` disables the hard cap**.
- `auto_wake_credits: int | null`: Currently remaining credits (`NULL` when disabled).
- `credit_pool_group_id: str`: Defaults to its own `resource_group_id` (shared credit attribution across spawned groups; never a lifecycle hierarchy).

**Execution rules**:
- **Credit recharge paths**:
  - **Human message (`from.kind == "user"`)**: Resets touched `credit_pool_group_id`s in ascending order unconditionally (`respect_paused=False`, setting `auto_wake_credits = auto_wake_credit_limit`) and wakes eligible targets even when `auto_wake_paused = true`; only non-`"user"` messages and quiet-channel root events are blocked by `auto_wake_paused`.
  - **Quiet-channel cooldown recharge**: When `hop_count == 0` and `(effective_now - prev_channel_updated_at).total_seconds() >= settings.auto_wake_idle_reset_seconds` (default `300`), resets touched non-paused `credit_pool_group_id`s (`respect_paused=True`) so unattended external workflow channels never permanently starve across independent incidents.
  - **Manual operator top-up**: `POST /v3/resource-groups/{group_id}/credits`.
- **When neither recharge condition applies and a non-`"user"` candidate has `auto_wake = true`** (`"user"` targets deduct zero credits):
  - The target's pool is `target_thread.resource_group_id` for internal `Thread` targets and `channel.resource_group_id` for external non-`"user"` members (`bot`, `workflow`, etc.). Locked in ascending `(pool_id, compact)` order, the Router atomically checks `auto_wake_paused = false` and (when `auto_wake_credit_limit IS NOT NULL`) decrements `auto_wake_credits` by `-1`:
    ```sql
    UPDATE kaly_resource_groups
    SET auto_wake_credits = auto_wake_credits - 1
    WHERE resource_group_id = :target_credit_pool_group_id
      AND auto_wake_paused = false
      AND auto_wake_credits > 0
    RETURNING auto_wake_credits;
    ```
  - **On hop cap, pause, or credit exhaustion (zero channel pollution)**: The message is **still committed to `kaly_channel_messages`** (zero data loss) and **no synthetic notice is injected into `kaly_channel_messages`**. Instead:
    1. Neither `Switchboard` wake item nor wake `MemberCallbackDelivery` is created for the blocked target (and it is omitted from `woken_members`);
    2. `DeliveryResult.blocked_members` records `BlockedMemberInfo(member=compact, reason="max_wake_hops_exceeded | auto_wake_paused | auto_wake_exhausted", remaining_credits=...)` internally for `ChannelSwitchboardSink` (behind `SwitchboardEgressGate`) and Control Plane telemetry (omitted from Member Plane HTTP responses and `_tool_reply` tool returns; internal `Thread` senders observe blocks via `auto_wake_blocked` `ThreadEvent`s below);
    3. When `from.kind == "thread"`, an explicit `auto_wake_blocked` `ThreadEvent` is persisted to the sender's `kaly_thread_events` in the same transaction (and forwarded over Control Plane `WS /v3/stream` when `include_execution_steps = true` on the target channel).
  - Note: `auto_wake = false` is a silent membership opt-out and does **not** emit `blocked_members` or `auto_wake_blocked`.
  - Zero-cost convergence hint: when remaining credits returned are `<= 2`, a `[budget: N auto-wakes left]` line is appended to the inbound message header to nudge the model to wrap up naturally or emit `DONE`.

### 5.3 Independent Emergency Manual Kill Switch (Always Available)

`kaly_resource_groups.auto_wake_paused: bool` exists independently of the energy-bucket toggle: operators can halt runaway automatic wake-ups at any time via `POST /v3/resource-groups/{group_id}/credits` (setting `auto_wake_paused = true`, with an optional `cascade_cancel_running` flag to stop active `Thread`s in the group). Quiet-channel cooldown recharge strictly respects `auto_wake_paused = true`.

---

## 6. Zero-Delay Signed Member Webhook Delivery (`MemberCallbackWorker`, LD-5 / LD-6)

External non-`thread` members (`bot`, `workflow`, etc.) can receive Channel events via persistent full-duplex `WS /v3/member/stream`, zero-delay signed HTTP webhooks (`PUT /v3/member/callback`), or **both simultaneously** with zero mutual delay:

1. **Worker-only ownership (`LD-5`)**: `MemberCallbackWorker` (`kaly.worker.member_callbacks`) is started exclusively inside `WorkerRuntime` (`MODE=worker | all`) and is never instantiated in stateless `MODE=gateway`.
2. **Zero-delay claim loop**: Subscribes to `MEMBER_CALLBACK_WAKE_CHANNEL` backed by periodic PG polling, claiming due rows from `kaly_member_callback_deliveries` via `WHERE status IN ('pending', 'delivering') AND next_attempt_at <= now() ORDER BY next_attempt_at ASC FOR UPDATE SKIP LOCKED` over partial index `ix_kaly_mcbd_claim`.
3. **Live re-verification without watermark suppression**: Immediately before outbound HTTP I/O, verifies in PG that the scope is not tombstoned, the `MemberCallback` registration still matches `channel_id`, and `(channel_id, actor_kind, actor_id)` is still a member of `channel_id` (marking stale rows `dropped`). Performs **zero `last_consumed_seq` suppression** and never mutates `last_consumed_seq` on `2xx` (watermarks are owned strictly by explicit `POST /v3/member/channels/{id}/ack`).
4. **Signed HTTP envelope & retries**: POSTs compact sorted JSON (`{delivery_id, message_id, channel_id, seq, event_type: "channel.message", trigger: "wake" | "message", member, message}`) with headers `X-Kaly-Message-Id`, `X-Kaly-Delivery-Id`, `X-Kaly-Timestamp`, and (when Worker-memory `KALY_MEMBER_WEBHOOK_SECRET` is configured) `X-Kaly-Signature: v1=<hmac-sha256>`. Retries `429` / `5xx` / transport errors with exponential backoff (respecting `Retry-After`) up to `max_attempts` (default `6`), and immediately marks non-retryable `4xx` as `failed`.
5. **Client-side `message_id` deduplication**: When a member simultaneously connects via `WS /v3/member/stream` and registers a webhook callback, `kaly_member.MemberClient` shares a single bounded `seen_message_ids` LRU cache across `run_stream()` and `dispatch_webhook()`, guaranteeing at-most-once handler execution per `message_id` with zero server-side grace-window delay.
