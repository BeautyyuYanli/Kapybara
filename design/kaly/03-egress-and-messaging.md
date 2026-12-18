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
    Router["Channel Router (Pure Homogeneous Message Bus)<br/>(Cold contract: enforces uniform kaly_channel_members write gate; rejects violations directly)"]
    subgraph Runtime["Thread Runtime (Harness-Agnostic Control Shell - Holds Lease & Retry Budget)"]
        Gate["Standalone EgressGate (Shared Rules Across All Harnesses)<br/>Path 1: Synchronous Tool/MCP Interception (reply_to / deliver_draft)<br/>Path 2: 4-State First-Line Buffered Stream Filter + Private Turn-End Recovery"]
        PA["Pydantic AI Harness<br/>Native Toolset + Text Stream"]
        EXT["External Harness (OAR / Claude / Codex...)<br/>Host MCP Server + Record Stream"]
        PA --> Gate
        EXT --> Gate
    end
    Gate -- "Only authorized joined-channel messages" --> Router
```

### 1.2 Actor-Neutral Homogeneous Envelope and Dual-Track Egress Division of Responsibilities

Every `ChannelMessage` stored in `kaly_channel_messages` is completely homogeneous — **zero `message_kind` split and zero `to` field**:

```json
{
  "message_id": "msg_019...",
  "seq": 42,
  "channel_id": "ch_019...",
  "from": { "kind": "user | thread | external_actor | ...", "id": "u_123", "display_name": "Alice" },
  "mentions": ["thread:th_019...", "user:u_456"],
  "origin": "user | notification | automation",
  "causation_id": "msg_019...",
  "correlation_id": "trace_...",
  "turn_id": "turn_019...",
  "content": { "text": "...", "attachments": [] },
  "metadata": {}
}
```

When rendered into an LLM `UserPromptPart`, a fixed header prefix identifies the sender, channel, and sequence (e.g., `[from: user:u_123 | channel: ch_019... | seq: 42]`, appending `| origin: <origin>` when `origin != "user"`).

On the outbound side, **every `Thread` performs 100% of its communication through joined writable `Channel`s** (`role IN ('member', 'moderator')`), using direct plain-text output as the primary path alongside the `reply_to` tool:

| Output Mechanism | Responsibility | Typical Scenarios |
| --- | --- | --- |
| **Direct plain-text output** (primary path) | **Primary response** at the end of a turn; the body remains 100% native Markdown. Starts with `@to: channel:<channel_id>` to target any joined writable `Channel` (implicitly defaulting to `origin_channel_id` **only** when the `Thread` has a single active writable joined channel, `set(authorized_channel_ids) == {origin_channel_id}`; multi-channel `Thread`s have no implicit default and must emit `@to: channel:<id>` or `DONE`), or outputs `DONE` alone to end silently | Standard Q&A, long-form analysis and code output, default root text streams of external harnesses |
| **`reply_to(to, content, mentions?, attachments?)` tool** (auxiliary / multi-channel path; `to` strictly `channel:<id>`) | **Mid-turn communication**, **posting to multiple joined `Channel`s in a single turn**, or **attaching explicit canonical `mentions` / managed attachments** | Sending a progress update before a long-running tool call, posting to a peer room while reporting to a coordinator channel, or attaching artifacts |

- **Deduplication rule**: If the full reply has already been sent via `reply_to` during the turn, outputting `DONE` at turn end is silently consumed by `EgressGate` and never enters any `Channel`. If the agent sends a progress update via `reply_to(to="channel:C1", content=...)` mid-turn and then delivers the final conclusion via plain text (explicit `@to: channel:C1`, or omitting `@to:` when `C1` is the sole active writable channel), both are valid messages.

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
     - `deliver_draft(draft_id, to, mentions?)`: binds a valid joined writable target (`to="channel:<id>"`) to the staged draft and commits it directly;
     - `discard_draft(draft_id)` / `DONE`: confirms the text was an internal working draft and silently discards it.
   - If compliance still fails after exhausting the retry budget, the turn terminates as `turn_failed(reason="egress_protocol_violation")`.

### 1.4 Uniform Multi-Channel Addressing Without `addressing_mode`

Kaly intentionally eliminates `addressing_mode` (`strict_addressed | implicit_default_recipient`). Every outbound target is uniformly a joined writable `channel:<channel_id>`:
- **Single-channel `Thread`s**: When the `Thread` holds a writable membership on **exactly one** active `Channel` (`set(authorized_channel_ids) == {origin_channel_id}`), plain-text output omitting `@to:` automatically binds to `default_channel_id = origin_channel_id`.
- **Multi-channel `Thread`s**: When a `Thread` holds writable memberships on 2 or more active `Channel`s, `default_channel_id` is `None` (no implicit default, preventing accidental cross-room replies even when woken by a single channel). The `Thread` inspects its rooms via `list_joined_channels()` / `list_channel_members(channel_id)` and must explicitly emit `@to: channel:<id>`, `DONE`, or `reply_to(to="channel:<id>", content=..., mentions=[...])` (omitting `@to:` enters `VIOLATION_HOLD` for private `deliver_draft` recovery).

---

## 2. Two-Layer Record Decoupling: Per-Thread Event & Transcript Stream vs. Homogeneous `Channel` Bus

Splitting `kaly_thread_events` and `kaly_channel_messages` satisfies three architectural requirements simultaneously: **lock-free single-writer guarantees per `Thread` via `fencing_token`**, **multi-channel deterministic context rebuild across a `Thread`'s lifetime**, and **preventing Agent A's internal tool steps from polluting Agent B's LLM context**:

| Dimension | Thread Event & Transcript Stream (`kaly_thread_events`) | Pure Homogeneous `Channel` Bus (`kaly_channel_messages`) |
| --- | --- | --- |
| **Ownership & Cardinality** | Strictly 1:1 owned by a single `Thread` (orthogonal to `Channel`s; a `Thread` may join `0..N` `Channel`s over its lifetime) | Owned by a single `ResourceGroup` (`1 : 0..N`); joined `M:N` by `0..N` `Thread`s and external/user actors within the same `namespace` |
| **Carried Payload** | Durable milestones (`turn_started/ended`, `tool_call`, `tool_result`, `checkpoint_saved`, `worker_lease_expired`, `config_changed`, `context_rebuilt`, `auto_wake_blocked`), authoritative conversational turns (`transcript_input`, `transcript_output`), and ephemeral `thinking_delta` | Immutable homogeneous `MessageEnvelope` (`from`, `mentions: TEXT[]`, `origin`, `causation_id`, `correlation_id`, `turn_id`, clean `content`, `metadata`): every participant — human user, Agent `Thread`, or `external_actor` — writes the exact same envelope shape |
| **Persistence & Coalescing Strategy** | **Milestones and `transcript_input/output` rows are written synchronously to DB** (monotonic per-thread `seq`, guarded by `fencing_token`); **high-frequency deltas are coalesced on the Worker side** and published to Redis Pub/Sub | **100% of committed messages are written transactionally to DB first** (`kaly_channel_messages` + `kaly_inbox_deliveries` + sender `transcript_output` / `auto_wake_blocked`) before publishing notifications; `STREAMING_AUTHORIZED` live body deltas flush immediately on first chunk and coalesce thereafter |
| **Frontend Presentation & Multi-Agent Boundary** | Pushed inline on a `channel` WS subscription when `include_execution_steps = true` for turns whose `origin_channel_id == channel_id` (plus `auto_wake_blocked` targeting `channel_id`), or subscribed directly via `target.kind = "thread"`; **never injected into another agent's LLM context** | Forms the **single ordered collaborative timeline** for each room; supports exact `mentioned_actor` filtering (`mentions @> ARRAY[:actor]`) on `GET /messages` and `POST /messages/search` |

---

## 3. Dataflow Pattern: Write-Ahead Durable Log + Live Fan-Out

### 3.1 Why Not Use a "Mandatory Always-On Background Pub/Sub History Collector"

If a long-lived background subscriber listens to ephemeral Pub/Sub and writes into a history database, any consumer restart, backlog, or disconnect causes silent history loss or permanent divergence from runtime `Checkpoint` state. Kaly adopts **Write-Ahead Durable Log + Live Fan-Out**:

```mermaid
flowchart LR
    Host["Host Control Plane (HTTP Control)"] -- "HTTP Control API" --> GW["kaly-gateway<br/>(Stateless - N Replicas)"]
    GW -- "Transactional write: messages / inbox / signals<br/>Read durable history by after_seq" --> DB[("Kaly PostgreSQL<br/>channel_messages (mentions GIN)<br/>thread_events (transcript idx)<br/>inbox_deliveries")]
    DB -- "SKIP LOCKED claim<br/>Lease + Fencing Token" --> WK["kaly-worker<br/>(Loop Worker Pool - M Replicas)<br/>Pydantic AI / Harness - EgressGate - Reverse Tunnel"]
    WK -- "Milestones / transcript_input & output / Checkpoint / Messages" --> DB
    WK -- "Coalesced Ephemeral Deltas<br/>+ Committed Seq notifications" --> LivePubSub["Redis Pub/Sub<br/>(Live Deltas & Control Nudges)"]
    GW -- "Wake / Steer / Cancel / Revocation nudges" --> LivePubSub
    LivePubSub -- "Live Fan-Out" --> GW
    LivePubSub -- "Control nudges (active Threads only)" --> WK
    GW -- "Multiplexed WS /v3/stream" --> Edge["Host Edge WS Gateway / Standalone Client<br/>(Instant live view; catch up via after_seq on reconnect)"]
    DB -. "Optional: async catch-up by seq cursor" .-> Proj["Audit / Billing / External Trace Projection"]
```

### 3.2 Exact Responsibilities of the Two Reader Roles

1. **Ephemeral Real-Time Consumers for Frontends / Upstreams (Ephemeral Observer)**: Subscribe via `WS /v3/stream` (**LD-1**). The server streams `replay_event` frames from DB for `seq > after_seq` up to `replay_end`, then transitions into `live_event` (advancing the cursor), `execution_step`, and `ephemeral_delta` (does not consume `seq`, not backfilled after disconnect). Slow subscribers are actively disconnected via `slow_subscription` / `4008 slow_consumer` and automatically converge on reconnect using their latest `seq`.
2. **Always-On Background Components (running inside `kaly-worker`, backed by PostgreSQL durable logs)**:
   - **Loop Worker Pool**: Consumes PostgreSQL `has_pending_work` / `kaly_inbox_deliveries` (Redis nudges reduce latency; DB fallback guarantees zero loss);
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
            U2["user:bob (member)"] --> C2["Room C2 (mention_only)"]
            C2 --> TM["Thread Main (member, auto_wake=true)"]
            C2 --> TR["Thread Reviewer (member, auto_wake=true)"]
            TM -- "reply_to(to='channel:C_sub')" --> CSub["Pairwise Channel C_sub"]
            CSub --> TS["Subagent Thread S (member, auto_wake=true)"]
        end

        subgraph T3["Topology 3: Cross-RG Resident Thread Joining Multiple Channels"]
            C3["RG-1 Channel C3"] --> TRes["RG-2 Resident Thread (member on C3 & C4)"]
            C4["RG-3 Channel C4"] --> TRes
        end
    end
```

### 4.1 Pure Homogeneous `Channel`s and Persisted `mentions` Filtering

- **Zero built-in system members**: Creating a `Channel` never auto-inserts hidden `system` or `user` rows. Every writer — including humans, external webhooks, and Agent `Thread`s — must appear explicitly in `kaly_channel_members` with `role IN ('member', 'moderator')`.
- **Uniform write gating across all callers**: Both `POST /v3/channels/{id}/deliver` and `EgressGate` pass through the exact same membership verification in `MessageRouter.deliver`:
  - `member` or `moderator`: allowed to write;
  - `observer` or non-member: rejected fail-closed with **`403 channel_write_forbidden`**;
  - archived channel or retired owner RG: rejected with **`409 channel_retired`**.
- **Persisted canonical `mentions: TEXT[]` with GIN index**:
  - `MessageRouter.deliver` resolves explicit `mentions` inputs plus inline `@<id>` / `@<kind:id>` tokens in `body_text` against current `kaly_channel_members`, deduplicates them into canonical `"kind:id"` strings (e.g., `["thread:th_1", "user:alice"]`), and persists them on `kaly_channel_messages.mentions` (indexed with a PostgreSQL GIN index `ix_kaly_cmsg_mentions`).
  - Callers query targeted mentions directly via `GET /v3/channels/{id}/messages?mentioned_actor=user:alice` or `POST /v3/messages/search` with `mentioned_actor`.

### 4.2 Unified `kaly_channel_members` Schema and `MessageRouter` Dispatch

`kaly_channel_members(channel_id, actor_kind, actor_id, thread_id, role, auto_wake, last_consumed_seq)` is the single authoritative table governing membership, write authorization, wake eligibility, and per-channel consumption cursors:

- **Three roles only**: `member`, `moderator`, `observer`.
- **Referential integrity & constraints**:
  - `thread_id` FK (`REFERENCES kaly_threads(thread_id) ON DELETE CASCADE`) is populated strictly when `actor_kind = 'thread'` (`CHECK ((actor_kind = 'thread' AND thread_id IS NOT NULL AND thread_id = actor_id) OR (actor_kind <> 'thread' AND thread_id IS NULL))`).
  - `auto_wake: bool` defaults to `true` for `thread` `member | moderator` rows and `false` otherwise (`CHECK (NOT auto_wake OR (actor_kind = 'thread' AND role <> 'observer'))`).
- **Wake routing rules (`MessageRouter.deliver`)**:
  - Candidate targets are active `Thread` members of the channel satisfying `actor_kind = 'thread'`, `role IN ('member', 'moderator')`, `auto_wake = true`, and `target != from` (no self-echo):
    - **`mention_only` (default)**: Wakes candidates present in resolved `mentions`. If `mentions` has no `Thread` targets and `origin == "user"`, falls back to `channel.default_responder` (if eligible). Non-human messages with no `Thread` mentions wake `0` threads.
    - **`moderator`**: Wakes candidates present in resolved `mentions` plus active `moderator`-role candidates.
    - **`broadcast`**: Wakes all eligible `auto_wake = true` `Thread` candidates (recommended with `auto_wake_credits` cap).
  - Non-woken `Thread` members (including `auto_wake = false` or `observer` threads) receive zero wake deliveries and incur zero compute cost; whenever a `Thread` is woken later on that channel, it catches up unread messages (`seq > kaly_channel_members.last_consumed_seq`) atomically without duplicates.

### 4.3 Cross-`ResourceGroup` Membership and Independent Lifecycle

- **`namespace` is the sole isolation boundary**: Any active `Thread` may join any active `Channel` in the same `namespace` (`POST /v3/channels/{id}/members` or `POST /v3/threads` `channel_memberships`), regardless of whether their owner `ResourceGroup`s match. Cross-`namespace` attempts fail closed with **`403 cross_namespace_forbidden`**.
- **Zero lifecycle coupling across groups or primitives**:
  - Archiving a `Channel` (or retiring its owner `ResourceGroup`) seals writes on that `Channel` and detaches its `Thread` memberships **without archiving participating `Thread`s**;
  - Archiving a `Thread` (or retiring its owner `ResourceGroup`) deletes that `Thread`'s membership rows **without archiving peer `Channel`s** and without scanning or mutating `kaly_channels.default_responder` on peer channels (archived defaults are filtered out at routing time; explicit `remove_channel_member` and `upsert_channel_member` demotion to `observer` / `auto_wake=false` clear `default_responder` on that `Channel`);
  - No synthetic cross-channel outbound mirror rows are needed because each `Thread`'s own `kaly_thread_events` (`transcript_input` / `transcript_output`) already preserves its complete multi-channel timeline deterministically.

---

## 5. Minimalist, Optional Anti-Loop Strategy for Multi-Agent Collaboration (LD-11)

Kaly uses **"soft prompt conventions + 2 minimal ironclad routing rules as the primary defense, backed by an optional/disableable single energy-bucket hard cap + an independent emergency manual kill switch"**:

### 5.1 Primary Defense (Enabled by Default, Zero False Positives)

1. **Soft prompt rule**: System prompts instruct agents to emit `DONE` and terminate silently upon receiving polite acknowledgments or pure confirmations from a non-human sender (`from.kind != "user"`).
2. **Routing rule 1 (No self-echo)**: `MessageRouter` hard-filters `target != from`, ensuring an agent posting to a channel never wakes itself.
3. **Routing rule 2 (No wake without mention + per-member `auto_wake`)**: `Channel` defaults to `mention_only`, and individual `Thread` memberships can opt out silently via `auto_wake = false` while retaining full write/read participation.

### 5.2 Optional Energy-Bucket Hard Cap (`blocked_threads` + Sender `auto_wake_blocked`)

Three minimalist columns are maintained on `kaly_resource_groups`:
- `auto_wake_credit_limit: int | null`: Configured maximum automatic wake credits per human interaction (e.g., `20`); **setting `NULL` disables the hard cap**.
- `auto_wake_credits: int | null`: Currently remaining credits (`NULL` when disabled).
- `credit_pool_group_id: str`: Defaults to its own `resource_group_id` (shared credit attribution across spawned groups; never a lifecycle hierarchy).

**Execution rules**:
- **When `origin != "user"` and a candidate `Thread` has `auto_wake = true`**:
  - The Router atomically checks `auto_wake_paused = false` and (when `auto_wake_credit_limit IS NOT NULL`) decrements `auto_wake_credits` by `-1` on the target `Thread`'s `credit_pool_group_id`:
    ```sql
    UPDATE kaly_resource_groups
    SET auto_wake_credits = auto_wake_credits - 1
    WHERE resource_group_id = :target_credit_pool_group_id
      AND auto_wake_paused = false
      AND auto_wake_credits > 0
    RETURNING auto_wake_credits;
    ```
  - **On pause or credit exhaustion (zero channel pollution)**: The message is **still committed to `kaly_channel_messages`** (zero data loss) and **no synthetic notice is injected into `kaly_channel_messages`**. Instead:
    1. No `InboxDelivery` is created for the blocked target;
    2. `DeliveryResult.blocked_threads` records `{"thread_id": ..., "reason": "auto_wake_paused | auto_wake_exhausted", "remaining_credits": ...}` (returned directly on `POST /v3/channels/{id}/deliver` and `reply_to` tool results);
    3. When `from.kind == "thread"`, an explicit `auto_wake_blocked` `ThreadEvent` is persisted to the sender's `kaly_thread_events` in the same transaction (and forwarded over `WS /v3/stream` when `include_execution_steps = true` on the target channel).
  - Note: `auto_wake = false` is a silent membership opt-out and does **not** emit `blocked_threads` or `auto_wake_blocked`.
  - Zero-cost convergence hint: when remaining credits returned are `<= 2`, a `[budget: N auto-wakes left]` line is appended to the inbound message header to nudge the model to wrap up naturally or emit `DONE`.
  - **Sole recharge paths**: Automatically reset to `auto_wake_credits = auto_wake_credit_limit` whenever a human sends a new message (`origin == "user"`), or manually topped up via `POST /v3/resource-groups/{group_id}/credits`.

### 5.3 Independent Emergency Manual Kill Switch (Always Available)

`kaly_resource_groups.auto_wake_paused: bool` exists independently of the energy-bucket toggle: operators can halt runaway automatic wake-ups at any time via `POST /v3/resource-groups/{group_id}/credits` (setting `auto_wake_paused = true`, with an optional `cascade_cancel_running` flag to stop active `Thread`s in the group).
