# Layer 2 (01): External Product Concepts, Real-Time Async Workbench, and Multi-Agent Collaboration Rooms

Back to Overview: [README.md](../../README.md) · Layer 2 Overview: [evolution/README.md](./README.md) · Layer 1 Storage Mapping: [foundation/02-existing-products-and-storage.md](../foundation/02-existing-products-and-storage.md) · Kaly Core Concepts: [kaly/concepts.md](../../kaly/concepts.md) · Decision Ledger: [decisions.md](../../decisions.md) (related: **LD-1 / LD-2 / LD-3 / LD-10 / LD-11**)

> **Document Scope**: This document serves as the **single external conceptual and interaction backbone for Dify Layer 2 (Evolution)**. It defines how the 5 underlying Kaly runtime primitives + 2 `api/` host concepts are folded for frontends, end users, and OpenAPI callers (**`Agent` / `Channel` / `Participant` / `Machine`** + a single unified `WS /ws/agent/v3`), and specifies the product and API design for upgrading from Layer 1's synchronous compatibility mode to a "real-time async collaboration workbench + multi-Agent collaboration rooms".

---

## 1. Underlying 7 Concepts -> Product-Layer Exposure Mapping (Visible vs. Hidden Boundaries)

Internally, `dify-agent` v3 preserves 5 orthogonal primitives (`ResourceGroup` / `Machine` / `Channel` / `Thread` / `Checkpoint`; see [kaly/concepts.md](../../kaly/concepts.md) §2), while Dify `api/` maintains `Agent` and `CallerScope` (see [foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) §2). Product users, frontend engineers, and OpenAPI integrators should not be exposed to 15 underlying tables or multi-entity lifecycle assembly details. Instead, those concepts fold into **4 intuitive first-class / on-demand product objects + 1 unified WebSocket**, with `api/` translating external IDs to internal IDs via `agent_v3_sessions`:

| External Product Concept | Exposure Level | Underlying Concept & `api/` Internal Mapping | Product Mental Model |
| --- | --- | --- | --- |
| **`Agent`** | **First-class object (directly exposed)** | `api/` `Agent` (including required bound PAT, config version snapshots, `Snapshot`, and future unified Memory) | "Which digital coworker to work with" — possesses identity, capabilities, permissions, and cross-session long-term memory |
| **`Channel`** | **First-class object (directly exposed)** | `api/`-side conversation/room record -> 1:1 backend binding to **`ResourceGroup` + primary `Channel`** (via `agent_v3_sessions`) | "The shared space where humans and one or more Agents collaborate continuously" — 1:1 chats and multi-Agent group chats use the exact same object with zero-migration promotion |
| **`Participant`** | **Secondary object (surfaced on demand)** | `v3` **`Thread`** (and explicit `kaly_channel_members` edge with `role: member \| moderator \| observer` and `auto_wake`) | Hidden by default in 1:1 chats (callers may omit `participant_id`); surfaces naturally in multi-Agent group chats, concurrent collaboration, removing/stopping a single Agent, or inspecting background subagents |
| **`Machine`** | **First-class object (exposed on demand for direct control)** | `v3` purely logical **`Machine`** (with M:N mounting, direct file/command operations, bounded `keep_awake`, and snapshots) | "The managed cloud computer attached to a session or user" — physical online/dormant state is completely transparent; files and commands can be operated independently of chat |
| **`CallerScope`** | **Completely hidden (implicitly derived)** | `api/`-internal `(tenant_id, agent_id, user_from, user_id)` | Automatically derived from Cookie / WebApp Passport / API Key / PAT auth context; callers are never asked to manage it manually |
| **`ResourceGroup`** | **Completely hidden (managed in backend)** | `v3` flat `ResourceGroup` | Surfaces externally as the two-stage lifecycle of a `Channel` (`retire` archives, destroys machines, and preserves read-only history vs. `DELETE` for full purge) and optional cross-session persistent `Machine` mounting |
| **`Checkpoint`** | **Completely hidden (exposed only via actions)** | `v3` disposable physical `Checkpoint / Harness Session` | Internal snapshot format is never exposed; externally surfaced only through three semantic actions: **`compact`** (compress context), **`rebuild`** (reset and reconstruct memory), and **`fork`** (branch a new channel) |

---

## 2. Interaction Paradigm Upgrade: From "Synchronous Function Call" to "Real-Time Async Collaboration Workbench"

To keep existing frontends unchanged in Layer 1, the `api/` edge retained a single-turn synchronous SSE compatibility bridge (see [foundation/02-existing-products-and-storage.md](../foundation/02-existing-products-and-storage.md) §3). In Layer 2, Dify product interactions converge uniformly on **"fast, idempotent HTTP control writes + a single long-lived `api_websocket` connection for real-time reads"**:

```text
[1. Persistent Observation Stream (multi-device sync, lossless reconnect catch-up)]
Client --(Cookie / Passport / first-frame auth)--> Nginx (/ws/agent/v3) --> api_websocket
  subscribe(channel_id, after_seq, include_execution_steps?)
    -> api_websocket validates CallerScope/RBAC and enforces role-based narrowing of channel access and include_execution_steps
    -> reuses multiplexed internal WS to kaly-gateway -> replay_event -> replay_end -> live_event & ephemeral_delta & execution_step

[2. Idempotent Control Writes (immediate 202 response, never holds HTTP workers)]
Client --> Dify API (Console / WebApp / OpenAPI)
  send message (wake / mid-turn steer) | withdraw | add/remove member | cancel | compact/rebuild | operate Machine
    -> api/ resolves CallerScope + RBAC + queries agent_v3_sessions to translate to internal IDs
    -> calls the corresponding kaly-gateway control or member endpoint and returns message_id immediately
    -> subsequent streamed text, conversational HITL prompts, Workflow callbacks, and execution steps are pushed in real time via WS [1]
```

### Minimal Frontend Single-Subscription Model and Tiered Observability Toggle (`WS /ws/agent/v3`)

1. **Subscribe to a single `channel_id` only**: After connecting to `api_websocket` (see [foundation/03-ws-edge-and-deployment.md](../foundation/03-ws-edge-and-deployment.md) §1 for topology), the frontend only needs to pass `channel_id` and its local consumed cursor `after_seq` to perform lossless reconnect replay and live incremental subscription — without manually tracking `thread_id`s of dynamically spawned subagents or multiple Agents in the channel.
2. **Tiered observability toggle (`include_execution_steps: bool`)**:
   - **Console / Developers / Authorized Admins**: When `include_execution_steps = true`, `api_websocket` -> `kaly-gateway` (see [kaly/05-interfaces.md](../../kaly/05-interfaces.md) §2.2) automatically attaches the persisted `kaly_thread_events` trajectories (`execution_step` frames for turns with `origin_channel_id == channel_id` plus `auto_wake_blocked` targeting `channel_id`) over the same `channel` subscription, and Console can additionally inspect separate pairwise subagent channels or `target.kind = "thread"` streams. The frontend collapses and attaches them to each conversation turn by `participant_id` + `turn_id` + `causation_message_id`;
   - **External WebApp EndUsers**: `api_websocket` forcibly locks `include_execution_steps = false` and permits subscribing only to the user-facing `Channel` (internal subagent delegation uses separate pairwise `Channel`s), ensuring zero leakage of internal execution traces, tool arguments, or subagent prompts.
3. **Legacy API compatibility policy**: The existing `/v1/chat-messages` single-turn synchronous SSE compatibility bridge can continue serving unmigrated external integrators without constraining the decoupled asynchronous contract of first-class v3 product APIs.

---

## 3. Core Capabilities and External API Surface of the Real-Time Async Workbench

### 3.1 `Channel` (Unified 1:1 and Group-Chat Interaction)

| Product Action | Conceptual Endpoint Shape | Backend Mapping & Key Experience |
| --- | --- | --- |
| **Start chat / create group / fork** | `POST .../channels` | Specifying 1 `agent_id` creates a 1:1 chat; specifying multiple creates a multi-Agent group chat (optional `dispatch_policy`, initial `machine`, and `fork_from_channel_id` summary seed; see [kaly/02-agent-loop.md](../../kaly/02-agent-loop.md) §2.3). Internally, `api/` provisions `ResourceGroup + Channel` (with explicit user + `Thread` members) and records `agent_v3_sessions` |
| **Send message anytime (incl. `steer` interjection)** | `POST .../channels/{id}/messages` | Supports structured `to` recipients, `reply_to`, and `attachments`. Sending while an Agent is running automatically acts as a mid-turn `steer` correction (taking effect at the next model or tool boundary without clicking Stop first). Maps internally to `POST /v3/member/channels/{id}/messages` (OBO) |
| **Withdraw unread message** | `DELETE .../channels/{id}/messages/{message_id}` | Withdraws a queued message before the Agent consumes it; maps to `POST /v3/threads/{id}/withdraw` (`{"message_id": ...}`) |
| **Fetch history & full-text search** | `GET .../channels/{id}/messages`<br/>`POST .../channels/search` | Cursor-paginated history and keyword search with optional canonical `target_member` filtering (`to_members` / `woken_members` GIN indexes); internal subagent communication lives on separate pairwise channels so end-user channels stay clean |
| **Conversational HITL & binary tool policy** | Normal `POST .../channels/{id}/messages` reply | Kaly enforces binary `allow \| deny` tool policies (no kernel-side blocking approval ledger; see [kaly/02-agent-loop.md](../../kaly/02-agent-loop.md) §3.2). When an Agent requires user confirmation, it asks conversationally in the `Channel` and yields cleanly to `idle`; the user's reply wakes the `Thread` without deadlocking the session |
| **Collaboration order & emergency brake** | `PATCH .../channels/{id}/settings`<br/>`POST .../channels/{id}/auto-wake` | Switches `targeted / moderator / broadcast`, configures the optional auto-wake credit limit (nullable to disable), or triggers the one-click `auto_wake_paused` emergency brake (`POST /v3/resource-groups/{id}/credits`) |
| **Two-stage termination** | `POST .../channels/{id}/retire`<br/>`DELETE .../channels/{id}` | `retire` archives the channel (immediately destroys billable `Machine`s, closes writes, and preserves read-only history); `DELETE` triggers `tombstones` for full physical purge |

### 3.2 `Participant` (Dynamic Membership Management and Execution Control)

| Product Action | Conceptual Endpoint Shape | Backend Mapping & Key Experience |
| --- | --- | --- |
| **Zero-migration 1:1-to-group promotion** | `POST .../channels/{id}/participants` | Adds a new or existing same-`namespace` `Agent` (`Thread`, `role: member \| moderator \| observer`, `auto_wake`) to any existing `Channel` via `POST /v3/threads` + `POST /v3/channels/{id}/members`; `channel_id` and message history stay completely continuous with zero data migration |
| **Remove member / update role** | `PATCH / DELETE .../channels/{id}/participants/{participant_id}` | Detaches a member edge (`DELETE /v3/channels/{id}/members`, optionally archiving a room-exclusive `Thread` via `POST /v3/threads/{id}/archive` while keeping the channel active); or updates `role` (`member \| moderator \| observer`) / `auto_wake` via `POST /v3/channels/{id}/members` |
| **Dual-mode execution cancellation** | `POST .../channels/{id}/cancel`<br/>`POST .../channels/{id}/participants/{participant_id}/cancel` | Can target the channel directly in 1:1 chats; supports **`cooperative`** (stops safely after finishing the current tool) and **`force`** (terminates immediately and injects an honest interruption notice on the next resume; see [kaly/02-agent-loop.md](../../kaly/02-agent-loop.md) §4.1) |
| **Context maintenance actions** | `POST .../channels/{id}/participants/{participant_id}/compact`<br/>`POST .../channels/{id}/participants/{participant_id}/rebuild` | `participant_id` may be omitted in 1:1 chats. `compact` triggers tiered compaction; `rebuild` discards the current physical `Checkpoint / Harness Session` and reconstructs baseline context from `ThreadEvent` Transcript Rebuild (`kaly_thread_events`) within the same `Participant` (`Thread`) identity (preserving ID, `channel_memberships`, and `Machine` mounts; see [kaly/02-agent-loop.md](../../kaly/02-agent-loop.md) §2.3) |

> For Direct `Machine` control APIs and cross-session persistent machine evolution, see [03-openapi-and-persistent-machines.md](./03-openapi-and-persistent-machines.md) §2–3.

---

## 4. Multi-Agent Collaboration Rooms (`owner_type = ROOM`) and Order Governance (LD-11)

Built on Kaly's single isomorphic `Channel`-scoped message bus, multi-Agent group chat requires no separate room storage model — it lands as a natural generalization of 1:1 sessions:

1. **Host and structural isomorphism (`1 Room = 1 ResourceGroup`)**:
   - Tracked in `api/` `agent_v3_sessions` with `owner_type = ROOM` / `owner_id = room_id` (or group `conversation_id`);
   - Structurally identical underneath: **1 `ResourceGroup` + 1 primary `Channel` + N `Participant`s (`Thread`s)**. Agents can share a group `Machine` for collaborative editing or mount separate `Machine`s and exchange artifacts via managed file references;
   - Clicking "Add Agent" in any 1:1 conversation appends a `Participant` (`Thread`) to `kaly_channel_members` in place with zero timeline disruption (resident `Thread`s from other same-`namespace` groups may also join directly).
2. **Explicit role semantics and `@AgentName` addressing**:
   - When a user types `@AgentName` in the UI/product layer, `api/` resolves it to the exact `thread:<thread_id>` within that channel (never substituting `agent:<agent_id>`, avoiding ambiguity when multiple instances of the same Agent exist in one group);
   - Every `Participant` in a channel holds an explicit membership row (`role: member | moderator | observer`, `auto_wake: bool`) in `kaly_channel_members` (see [kaly/03-egress-and-messaging.md](../../kaly/03-egress-and-messaging.md) §4.2):
     - `member`: formal writable group member participating according to the channel's `dispatch_policy` and its `auto_wake` toggle;
     - `moderator`: writable coordinator role woken alongside explicitly mentioned `member`s when `dispatch_policy = moderator`;
     - `observer`: read-only participant (`auto_wake = false`, blocked from writing with `403 channel_write_forbidden`) suitable for passive auditing or read-only inspection; background subagents communicate over dedicated pairwise `Channel`s rather than a special role.
3. **Unobtrusive anti-loop UX and emergency brake**:
   - Rooms default to `dispatch_policy = targeted` + no self-echo + soft prompt convergence (output `DONE` silently for pure acknowledgments or pleasantries);
   - Tenant/room administrators can enable or disable the **optional auto-wake credit bucket** in settings (leaving `auto_wake_credit_limit` empty/null imposes no hard limit; setting a positive integer refills the budget on new human messages or when clicking "Refill Credits");
   - A persistent **one-click emergency brake button** at the top of the room (calling `POST /v3/resource-groups/{id}/credits` with `auto_wake_paused = true`) immediately freezes inter-Agent automatic waking (reporting `blocked_members` + sender `auto_wake_blocked` events) while always preserving direct human control.

---

## 5. Evolution Comparison Across Dify's Six Product Entry Points

The table below shows how all 6 Dify product entry points converge onto the unified `Agent` / `Channel` / `Participant` / `Machine` + `WS /ws/agent/v3` contract once Layer 2 is complete:

| Product Entry Point | Auth & Isolation Model | Layer 2 Product Experience | Underlying `api/` Mapping & Reuse Path |
| --- | --- | --- | --- |
| **Console Preview / Build** | Console Cookie + `AGENT_PREVIEW` / `AGENT_EDIT` RBAC | Single-active rotating Preview `Channel` / dedicated `BUILD_DRAFT` `Channel + Machine`; supports mid-turn `steer`, conversational HITL, full collapsible execution steps (`include_execution_steps = true`), and Direct Machine panel | Upgrade `api/services/agent/console_runtime.py`, `build_session_service.py`, `agent_app_sandbox.py` |
| **WebApp / Explore** | WebApp Passport + `CallerScope` | Asynchronous multi-conversation `Channel`s (conversation lists query `api`-local `agent_v3_sessions` only); supports interjection, withdrawal, conversational HITL, file attachments, and multi-device sync (`include_execution_steps = false` enforced) | Upgrade `api/controllers/web/{conversation,message,completion}.py` + `api_websocket` |
| **Multi-Agent Collaboration Rooms** | Console / WebApp member RBAC | Multiple `Participant`s sharing one `Channel`; supports zero-migration 1:1 promotion, role/auto-wake switching, `targeted / moderator / broadcast`, and one-click auto-wake brake | Add room & membership endpoints reusing the same `Channel` / `Participant` / `WS` contract |
| **Workflow / Chatflow** | Host App / Workflow permissions | Asynchronous non-blocking `DifyAgentNode` (Graphon `ExternalWait` releasing Celery Workers) and bidirectional `handoff`/`resume`; standard Workflows group per Run, Chatflows group per Conversation with orthogonal `Channel`s and `Thread`s | Upgrade `api/core/workflow/nodes/agent_v2/agent_node.py` + async `WorkflowTool` replacement + `actor-callbacks` (see [02-workflow-bidirectional-actors.md](./02-workflow-bidirectional-actors.md)) |
| **Console Logs, Search & Analytics** | `AGENT_LOG_MANAGE` RBAC | Session lists and user display names query `api`-local `agent_v3_sessions`; details/exports read `Channel` messages and step events directly; full-text search enforces channel-scope authorization and optional `target_member` filtering | Upgrade `api/controllers/console/agent/roster.py`, `log_export.py` |
| **Open API `/openapi/v1`** | Required bound PAT (`PersonalAccessTokenPolicy`) + real-time RBAC | Exposes canonical `Agent` / `Channel` / `Participant` / `Machine` / async `Workflow` and `WS` endpoints; doubles as the unified outbound protocol for `agent-stub -> difyctl` | Extend `api/controllers/openapi/app_run.py` and `pat_resource_type` (see [03-openapi-and-persistent-machines.md](./03-openapi-and-persistent-machines.md)) |
