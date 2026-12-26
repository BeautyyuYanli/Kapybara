# Layer 1 - 02: Existing Dify Products, Host Ownership Matrix, and Storage Boundaries

Back to Layer 1 Overview: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Global Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-4 / LD-7 / LD-11 / LD-12**)

---

## 1. Storage Ownership Boundary (LD-4 / LD-11)

Because Kaly intentionally excludes `Channel`s and product conversations (**LD-11**), single write ownership splits cleanly across the two logical databases (zero cross-DB SQL JOINs):
- **Dify `api` DB owns**: Product catalogs (`Agent`, `App`), Conversations / Rooms, user-facing chat messages (idempotently ingesting Kaly `reply_committed` Outbox callbacks by `event_id`), `agent_v3_sessions` mapping index, `agent_actor_links`, and billing/monitoring aggregates.
- **Kaly DB owns**: Persistent `Thread` execution state, integrated `Switchboard` inbox/sources, faithful `kaly_thread_events` execution trajectory, `control_plane` `Checkpoint`s, `ToolEffect`s, `kaly_outbound_deliveries`, and logical `Machine`s / `Snapshot`s.

---

## 2. Existing Dify Product Host -> Kaly `ResourceGroup` Ownership Matrix (LD-12)

`ResourceGroup`s are completely flat (zero parent-child hierarchy). Conversationless execution flows own 1 `ResourceGroup` per Run; conversational products own 1 `ResourceGroup` per `Conversation`; Console Build debugging owns 1 `ResourceGroup` per `BUILD_DRAFT`:

| Product Scenario | Dify Host (`owner_type` / `owner_id`) | Kaly Mapping & Switchboard Binding | Stage-2 `retire` | Stage-3 `tombstones` |
| --- | --- | --- | --- | --- |
| **WebApp / Explore / Service API chat** | `CONVERSATION` / `conversation_id` | 1 `ResourceGroup` + 1 `Thread` bound to `source_id = "conv:<conversation_id>"` | On conversation archive/delete | Deletion of Conversation / Agent / App / Tenant |
| **Central Agent DM** | `CONVERSATION` / default DM ID | 1 `ResourceGroup` per `CallerScope`; "New topic" rotates cleanly (create new + `retire` old) | On reset/rotation | Deletion of Conversation / Agent / Tenant |
| **Console Preview** | `CONVERSATION` (`AgentDebugConversation`) | Single-active rotation per `(agent_id, account_id)` | On refresh / panel close | Deletion of App / Agent / Tenant or retention |
| **Console Build** | `BUILD_DRAFT` / `build_draft_id` | Exclusive `ResourceGroup` + `Thread` + mutable `Machine`; `Apply` captures `Snapshot` first, retires old group post-commit | On Apply / Discard / Refresh | Deletion of draft / Agent / Tenant |
| **Standard Workflow / Trigger / Pipeline** | `WORKFLOW_RUN` / `workflow_run_id` | `1 WorkflowRun = 1 ResourceGroup`; each `DifyAgentNode` / branch runs a `Thread` bound to `source_id = "workflow:<run_id>"`; **never `retire` while `PAUSED`** | Immediately on terminal Run state or manual Stop while `PAUSED` | Deletion of Workflow / App / Tenant or retention |
| **Chatflow (`ADVANCED_CHAT`)** | `CONVERSATION` / `conversation_id` | Unified 1 `ResourceGroup`; `continue=True` reuses persistent `Thread` + `Machine`; `continue=False` creates ephemeral per-turn `Thread` archived via `POST /v3/threads/{id}/archive` (optional `retire_exclusive_machines=true`) when the turn ends | Entire group on Conversation delete; per-turn ephemeral `Thread` archive on Run end | Deletion of Conversation / App / Tenant |
| **Nested `Workflow-as-Tool`** | Child `WORKFLOW_RUN` | Independent flat `ResourceGroup` (cross-App isolation); parent-child cascade driven by Dify `agent_actor_links` | Immediately when child Run finishes | Deletion of owning App / Tenant |
| **Subagent** | Parent `ResourceGroup` | Child `Thread` orchestrated by Dify `api/` inside the parent `ResourceGroup` (zero internal Kaly `Thread -> Thread` delivery) | Cascading with parent group, or early `POST /v3/threads/{id}/archive` | Parent group Tombstone |
| **Evaluation** | `EVALUATION_RUN_ITEM` | Isolated `ResourceGroup` + `pinned` config snapshot | Immediately after each sample finishes | Deletion of Eval / Agent / Tenant |

- **Member departure / RBAC change / PAT invalidation**: Never `retire`s or `tombstone`s tenant business groups; triggers only `POST /v3/revocations` + edge stream disconnect.

---

## 3. Thin Compatibility Bridges & Console Read Paths

1. **Legacy synchronous SSE chat endpoints (`/chat-messages`, `/v1/chat-messages`)**: `api/` persists the user message locally, resolves `agent_v3_sessions`, posts to Kaly `POST /v3/threads/{thread_id}/inbox(source_id="conv:<id>")`, consumes Kaly's SSE `GET /v3/threads/{thread_id}/stream?after_seq=...&include_deltas=true` until `reply_committed` / `turn_ended`, and translates frames into legacy SSE format; `/stop` maps to `POST /v3/threads/{id}/cancel(mode="force")`.
2. **Transitional Layer-1 `DifyAgentNode`**: Posts task to `POST /v3/threads/{id}/inbox` and consumes SSE until `turn_ended` (Layer 2 upgrades to non-blocking Graphon `ExternalWait` + `OutboundCallbackWorker`).
3. **`agent_v3_sessions` thin index**: Maps `(tenant_id, app_id, agent_id, owner_type, owner_id, user_from, user_id)` to `(resource_group_id, thread_id)` for fast local RBAC listing, `wake-admission`, revocation translation, and `App`/`Agent` deletion fan-out to `POST /v3/tombstones(scope_type="resource_group")`.
4. **Console Logs, Trajectory & Sandbox Panel**: Conversation history and full-text search query Dify's own conversation message tables; white-box execution step details read `GET /v3/threads/{id}/events`; Sandbox file panel proxies to Kaly Direct `Machine` API (`files/{read,write,upload,download}` via OpenSOL `Connection.transfer`, after verifying caller ownership in `api/`).
