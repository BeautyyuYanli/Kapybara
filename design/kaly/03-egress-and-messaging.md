# Kaly Runtime Design 03: Standalone Egress Gateway (`EgressGate`) and Orthogonal Homogeneous `Channel` Bus

Back to Kaly Overview: [README.md](./README.md) | Core Concepts: [concepts.md](./concepts.md) | Global Decision Log: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-3 / LD-5 / LD-10 / LD-11**)

---

## 1. Harness-Agnostic Standalone `EgressGate` and Dual-Track Collaborative Output (LD-3)

### 1.1 Why Decouple `EgressGate` Between the Thread Runtime and Channel Router

- **Do not embed it in Pub/Sub or the Router**: If a shared channel synthesizes corrective prompts and pushes them back to the model, invalid messages leak to other subscribers, the transport layer becomes tightly coupled to LLM prompts, and unbounded retry loops are introduced. The Channel Router must maintain a cold contract (accepting only structurally and authorization-valid `MessageEnvelope` payloads, and immediately returning a typed error otherwise).
- **Do not hardwire it inside Pydantic AI**: Relying on Pydantic AI's proprietary `output_validator` prevents reuse when integrating external black-box harnesses bridged through OAR (Claude Code, Codex, OpenCode, Pi, etc.).

Therefore, `EgressGate` sits as an independent module between the **Thread Runtime control shell and the Channel Router**, uniformly governing all tool and text egress across every harness:

```mermaid
flowchart TB
    Service["ChannelMemberService + 3-Stage MessageRouter (Pure Homogeneous Message Bus)<br/>(Cold contract: enforces uniform kaly_channel_members write gate, structured to/reply_to, and hop_count/credits)"]
    subgraph Runtime["Thread Runtime (Harness-Agnostic Control Shell - Holds Lease & Retry Budget)"]
        Gate["Standalone EgressGate (Shared Rules Across All Harnesses)<br/>Path 1: Synchronous Tool/MCP Interception (reply_to / deliver_draft)<br/>Path 2: 4-State First-Line Buffered Stream Filter + Private Turn-End Recovery"]
        PA["Pydantic AI Harness<br/>Native Toolset + Text Stream"]
        EXT["External Harness (OAR / Claude / Codex...)<br/>Host MCP Server + Record Stream"]
        PA --> Gate
        EXT --> Gate
    end
    Gate -- "Only authorized joined-channel messages" --> Service
```

### 1.2 Actor-Neutral Homogeneous Envelope and Dual-Track Egress Division of Responsibilities

Every `ChannelMessage` stored in `kaly_channel_messages` is completely homogeneous and Member-pure — **zero `message_kind` split, zero internal `turn_id` / `origin` / `causation_id` / `correlation_id`, and zero free-text Markdown `@` scanning**:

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

When rendered into an LLM `UserPromptPart`, a fixed header prefix identifies the sender, channel, sequence, message ID, and structured addressing (e.g., `[from: user:u_123 | channel: ch_019... | seq: 42 | message_id: msg_019... | reply_to: msg_018... | to: thread:th_019...]`).

On the outbound side, **every `Thread` performs 100% of its communication through joined writable `Channel`s** (`role IN ('member', 'moderator')`), using direct plain-text output as the primary path alongside the `reply_to` tool — both committing through `ChannelMemberService`:

| Output Mechanism | Responsibility | Typical Scenarios |
| --- | --- | --- |
| **Direct plain-text output** (primary path) | **Primary response** at the end of a turn; the body remains 100% native Markdown. Starts with `@to: channel:<channel_id>` to target any joined writable `Channel` (implicitly defaulting to `origin_channel_id` **only** when the `Thread` has a single active writable joined channel, `set(authorized_channel_ids) == {origin_channel_id}`; multi-channel `Thread`s have no implicit default and must emit `@to: channel:<id>` or `DONE`), or outputs `DONE` alone to end silently | Standard Q&A, long-form analysis and code output, default root text streams of external harnesses |
| **`reply_to(channel_id, content, to?, reply_to?, attachments?)` tool** (auxiliary / multi-channel path) | **Mid-turn communication**, **posting to multiple joined `Channel`s in a single turn**, or **attaching explicit canonical `to` recipients (`"kind:id"`), same-channel `reply_to` (`message_id`), or managed attachments** | Sending a progress update before a long-running tool call, addressing a peer bot or subagent channel, quoting a specific message, or attaching artifacts |

- **Deduplication rule**: If the full reply has already been sent via `reply_to` during the turn, outputting `DONE` at turn end is silently consumed by `EgressGate` and never enters any `Channel`. If the agent sends a progress update via `reply_to(channel_id="C1", content=...)` mid-turn and then delivers the final conclusion via plain text (explicit `@to: channel:C1`, or omitting `@to:` when `C1` is the sole active writable channel), both are valid messages.
- **User-only `reply_to` auto-population**: When `reply_to` is omitted on `EgressGate.commit_chat_message(..., trigger_message=...)`, `EgressGate` auto-populates `reply_to = trigger_message.message_id` **only** when `trigger_message.from_kind == "user"` on the same `target_channel_id`. Replies to non-`"user"` messages leave `reply_to = None` unless explicitly specified, preventing accidental reactive ping-pong loops.

### 1.3 Dual-Path Integration and the 4-State First-Line Buffered Streaming State Machine

1. **Path 1: Synchronous Tool/MCP Interception (`reply_to` / `deliver_draft`)**
   - Pydantic AI invokes `EgressGate.validate_and_commit(...)` through its Native Toolset, while Machine-hosted OAR harnesses invoke it through Worker's **`/mcp/runtime` MCP Server over the Reverse-H2 Transport Channel** ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §2.2).
   - If `channel_id` is unknown, archived, or the `Thread` lacks a writable membership (`member | moderator`), `EgressGate` refuses to write and returns a structured error (`channel_write_forbidden` / `not_found`, translated to `ModelRetry` / Tool Error in Pydantic AI or MCP `isError: true` in OAR harnesses), letting the model self-correct natively within the current turn.
2. **Path 2: 4-State First-Line Buffered Stream Filter (Direct Plain-Text Output)**
   - Native `ThinkingPart` / `<think>` blocks go directly to the private `Thread` stream (`thinking_delta`) and bypass this state machine.
   - Every `text_delta` emitted by any harness passes through this state machine:

```text
[State 1: HEADER_BUFFERING]
  Buffer initial text_delta chunks (skip leading whitespace; buffer up to 128 bytes or until first '\n')
  Do not push deltas to any Channel during this phase
    │
    ├─ Exact match for `DONE` (trailing whitespace only)
    │    └─> [State 3: SILENT_SUPPRESS]
    │          Push no message to any channel (if non-empty body unexpectedly follows, enter VIOLATION_HOLD)
    │
    ├─ Matches `@to: channel:<channel_id>` AND passes writable membership check
    │    └─> [State 2: STREAMING_AUTHORIZED(channel_id)]
    │          Strip the first-line `@to:` header (never stored or displayed on the Channel)
    │          Stream subsequent body deltas immediately to `channel:<channel_id>` subscribers
    │
    ├─ No `@to:` prefix AND turn has an implicit `default_channel_id`
    │    (i.e. `origin_channel_id` is the Thread's SOLE active writable joined channel:
    │     `set(authorized_channel_ids) == {origin_channel_id}`)
    │    └─> [State 2: STREAMING_AUTHORIZED(default_channel_id)]
    │          Immediately flush buffered body text and stream to `default_channel_id`
    │
    └─ Explicit invalid/unauthorized `@to:` target OR no `default_channel_id`
         (including multi-channel Threads omitting `@to:`)
         └─> [State 4: VIOLATION_HOLD]
               Immediately suppress channel delta streaming (zero cross-channel leakage; stays in internal debug stream)
               Stage the full body as a temporary draft (`draft_id`) and trigger private turn-end recovery
```

3. **`deliver_draft` Zero-Rewrite Recovery**:
   - When entering `VIOLATION_HOLD`, `EgressGate` does not force the model to rewrite an entire long response. Within a bounded retry budget (e.g., max 2), the Thread Runtime initiates a private corrective round exposing two lightweight tools uniformly via Native Toolset / MCP:
     - `deliver_draft(draft_id, channel_id, to?, reply_to?)`: binds a valid joined writable `channel_id` (plus optional canonical `to` recipients and optional same-channel `reply_to`) to the staged draft and commits it directly;
     - `discard_draft(draft_id)` / `DONE`: confirms the text was an internal working draft and silently discards it.
   - If compliance still fails after exhausting the retry budget, the turn terminates as `turn_failed(reason="egress_protocol_violation")`.

### 1.4 Uniform Multi-Channel Addressing Without `addressing_mode`

Kaly intentionally eliminates `addressing_mode` (`strict_addressed | implicit_default_recipient`). Every outbound target is uniformly a joined writable `channel_id`:
- **Single-channel `Thread`s**: When the `Thread` holds a writable membership on **exactly one** active `Channel` (`set(authorized_channel_ids) == {origin_channel_id}`), plain-text output omitting `@to:` automatically binds to `default_channel_id = origin_channel_id`.
- **Multi-channel `Thread`s**: When a `Thread` holds writable memberships on 2 or more active `Channel`s, `default_channel_id` is `None` (no implicit default, preventing accidental cross-room replies even when woken by a single channel). The `Thread` inspects its rooms via `list_joined_channels()` / `list_channel_members(channel_id)` and must explicitly emit `@to: channel:<id>`, `DONE`, or `reply_to(channel_id="<id>", content=..., to=[...], reply_to=...)` (omitting `@to:` enters `VIOLATION_HOLD` for private `deliver_draft` recovery).

---

## 2. Two-Layer Record Decoupling: Per-Thread Event & Transcript Stream vs. Homogeneous `Channel` Bus

Splitting `kaly_thread_events` and `kaly_channel_messages` satisfies three architectural requirements simultaneously: **lock-free single-writer guarantees per `Thread` via `fencing_token`**, **multi-channel deterministic context rebuild across a `Thread`'s lifetime**, and **preventing Agent A's internal tool steps from polluting Agent B's LLM context**:

| Dimension | Thread Event & Transcript Stream (`kaly_thread_events`) | Pure Homogeneous `Channel` Bus (`kaly_channel_messages`) |
| --- | --- | --- |
| **Ownership & Cardinality** | Strictly 1:1 owned by a single `Thread` (orthogonal to `Channel`s; a `Thread` may join `0..N` `Channel`s over its lifetime) | Owned by a single `ResourceGroup` (`1 : 0..N`); joined `M:N` by `0..N` `Thread`s and external/user actors within the same `namespace` |
| **Carried Payload** | Durable milestones (`turn_started/ended`, `tool_call`, `tool_result`, `checkpoint_saved`, `worker_lease_expired`, `config_changed`, `context_rebuilt`, `auto_wake_blocked`), authoritative conversational turns (`transcript_input`, `transcript_output`), and ephemeral `thinking_delta` | Immutable homogeneous `MessageEnvelope` (`from`, structured `to: TEXT[]`, optional `reply_to`, optional `stream_id`, causal `hop_count`, `woken_members: TEXT[]`, clean `content`, `metadata`): every participant — human `user`, internal `Thread`, external `bot`, or `workflow` — writes the exact same envelope shape and emits uniform `ephemeral_delta` frames (`{from, stream_id, part_index, delta: {kind: "text_delta" \| "reset" \| "abort", text?, reason?}}`) |
| **Persistence & Coalescing Strategy** | **Milestones and `transcript_input/output` rows are written synchronously to DB** (monotonic per-thread `seq`, guarded by `fencing_token`); **high-frequency deltas are coalesced on the Worker side** and published to Redis Pub/Sub | **100% of committed messages are written transactionally to DB first** (`kaly_channel_messages` + `kaly_inbox_deliveries` + `kaly_member_callback_deliveries` + sender `transcript_output` / `auto_wake_blocked`) before publishing notifications; `STREAMING_AUTHORIZED` live body deltas (and external `publish_delta` / `/deltas` frames) flush immediately on first chunk and coalesce thereafter under a shared `stream_id` |
| **Frontend Presentation & Multi-Agent Boundary** | Pushed inline on Control Plane `WS /v3/stream` channel subscriptions when `include_execution_steps = true` for turns whose `origin_channel_id == channel_id` (plus `auto_wake_blocked` targeting `channel_id`), or subscribed directly via `target.kind = "thread"`; **never leaked to Member Plane `WS /v3/member/stream` and never injected into another agent's LLM context** | Forms the **single ordered collaborative timeline** for each room; supports exact `woken_only=true` filtering (`woken_members @> ARRAY[:me]`) on Member Plane and `target_member` filtering (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`) on Control Plane `GET /messages` and `POST /messages/search` |

---

## 3. Dataflow Pattern: Write-Ahead Durable Log + Live Fan-Out

### 3.1 Why Not Use a "Mandatory Always-On Background Pub/Sub History Collector"

If a long-lived background subscriber listens to ephemeral Pub/Sub and writes into a history database, any consumer restart, backlog, or disconnect causes silent history loss or permanent divergence from runtime `Checkpoint` state. Kaly adopts **Write-Ahead Durable Log + Live Fan-Out**:

```mermaid
flowchart LR
    Host["Host Control Plane & External Members<br/>(/v3/*, /v3/member/*, WS /v3/member/stream)"] -- "HTTP Control & Member API + WS publish_delta" --> GW["kaly-gateway<br/>(Stateless - N Replicas)"]
    GW -- "Transactional write: messages / inbox / callbacks / signals<br/>Read durable history by after_seq" --> DB[("Kaly PostgreSQL (16 Tables)<br/>channel_messages (to/woken GIN, reply_to)<br/>inbox_deliveries · member_callback_deliveries<br/>thread_events (transcript idx)")]
    DB -- "SKIP LOCKED claim<br/>Threads + MemberCallbackWorker" --> WK["kaly-worker<br/>(Loop & Callback Worker Pool - M Replicas)<br/>Pydantic AI / Harness · EgressGate · MemberCallbackWorker"]
    WK -- "Milestones / transcript / Checkpoint / Messages / Callback status" --> DB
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
   - **Loop Worker Pool**: Consumes PostgreSQL `has_pending_work` / `kaly_inbox_deliveries` (Redis `kaly:wake` nudges reduce latency; DB fallback guarantees zero loss);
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
            TM -- "reply_to(channel_id='C_sub')" --> CSub["Pairwise Channel C_sub"]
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
- **Single unified write gate (`ChannelMemberService`)**: External HTTP `POST /v3/member/channels/{id}/messages` and internal `Thread` `EgressGate` execute the exact same domain pipeline in `ChannelMemberService` -> `MessageRouter.deliver`:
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
     - For each internal `"thread:<tid>"` in `woken_members`: locks `Thread`s in ascending `thread_id` order, inserts `InboxDelivery(target_thread_id=tid, channel_message_id=msg.message_id)`, and queues post-commit `WAKE_CHANNEL` + `thread_control_key(tid)` `"steer"` nudges.
     - For non-self non-`thread` members of `channel_id` with matching `kaly_member_callbacks` (`channel_ids IS NULL OR channel_id = ANY(channel_ids)`): inserts `MemberCallbackDelivery(trigger="wake")` when `mode == "wake"` and `compact in woken_members`, or `trigger="message"` when `mode == "all"`, and queues an immediate post-commit `MEMBER_CALLBACK_WAKE_CHANNEL` nudge.
  - Non-woken members (including `auto_wake = false` or `observer` members) receive zero wake deliveries and incur zero compute cost; when woken later, internal `Thread`s catch up unread messages (`seq > last_consumed_seq`) atomically, and external members catch up via `after_seq="unread"` or `unread_only=true`.

### 4.3 Cross-`ResourceGroup` Membership and Independent Lifecycle

- **`namespace` is the sole isolation boundary**: Any active `Thread` may join any active `Channel` in the same `namespace` (`POST /v3/channels/{id}/members` or `POST /v3/threads` `channel_memberships`), regardless of whether their owner `ResourceGroup`s match. Cross-`namespace` attempts fail closed with **`403 cross_namespace_forbidden`**.
- **Zero lifecycle coupling across groups or primitives**:
  - Archiving a `Channel` (or retiring its owner `ResourceGroup`) seals writes on that `Channel` and detaches its `Thread` memberships **without archiving participating `Thread`s**;
  - Archiving a `Thread` (or retiring its owner `ResourceGroup`) deletes that `Thread`'s membership rows **without archiving peer `Channel`s** and without scanning or mutating `kaly_channels.default_responder` on peer channels (archived defaults are filtered out at routing time; explicit `remove_channel_member` and `upsert_channel_member` demotion to `observer` / `auto_wake=false` clear `default_responder` on that `Channel`);
  - No synthetic cross-channel outbound mirror rows are needed because each `Thread`'s own `kaly_thread_events` (`transcript_input` / `transcript_output`) already preserves its complete multi-channel timeline deterministically.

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
    1. Neither `InboxDelivery` nor wake `MemberCallbackDelivery` is created for the blocked target (and it is omitted from `woken_members`);
    2. `DeliveryResult.blocked_members` records `BlockedMemberInfo(member=compact, reason="max_wake_hops_exceeded | auto_wake_paused | auto_wake_exhausted", remaining_credits=...)` internally for `EgressGate` and Control Plane telemetry (omitted from Member Plane HTTP responses and `_tool_reply_to` tool returns; internal `Thread` senders observe blocks via `auto_wake_blocked` `ThreadEvent`s below);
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
