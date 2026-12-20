# Moved from Kaly: `actor_links` (`ExecutionActor` Parent-Child Invocation Graph)

Back to Moved-from-Kaly Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Bidirectional Workflow Actors: [../evolution/02-workflow-bidirectional-actors.md](../evolution/02-workflow-bidirectional-actors.md) · Standalone `v3` Core: [../../v3/01-runtime-and-storage.md](../../kaly/01-runtime-and-storage.md)

---

## 1. Why `v3_actor_links` Was Moved Out of Kaly Core

An earlier draft of `design/kaly/` placed a polymorphic `v3_actor_links(parent_actor_id, child_actor_id)` table and `POST/DELETE /v3/actor-links` endpoints inside Kaly's PostgreSQL database. Auditing its responsibilities against Kaly's existing primitives revealed that it was leaking Dify's heterogeneous `Thread <-> WorkflowRun` orchestration graph into Kaly:

1. **Redundant with `kaly_channel_members` for cross-group messaging**: `v3` already enforces uniform write authorization and cross-group `M:N` participation via `kaly_channel_members(role="member" | "moderator")`; keeping a second authorization edge in `v3_actor_links` violated `v3` Invariant #3 ([kaly/concepts.md](../../kaly/concepts.md) §5).
2. **Redundant with `kaly_resource_groups.credit_pool_group_id`**: Anti-loop credit attribution is already a direct column on `kaly_resource_groups` set at group creation time.
3. **Redundant with `kaly_channel_members` for multi-channel addressing**: `EgressGate` determines single-channel implicit defaults vs. explicit `@to: channel:<id>` addressing directly from the `Thread`'s active writable rows in `kaly_channel_members`.
4. **Dual-write ownership violation (`DIFY-EXT-02`)**: Storing Dify-specific `workflow_run:*` actor IDs in Kaly PostgreSQL split write ownership of the `WorkflowRun <-> Thread` parent-child graph across both `api` DB and Kaly DB.
5. **Same-group `ResourceGroup.retire` already covers same-group Subagents**: Retiring a `ResourceGroup` in Kaly already force-stops and archives every `Thread` in that group without needing an extra link table.

Consequently, `v3_actor_links` and `POST/DELETE /v3/actor-links` were removed from `design/kaly/` (reducing Kaly PostgreSQL from 15 to 14 core tables), and ownership of the cross-engine `ExecutionActor` parent-child graph moved back to Dify `api/`.

---

## 2. Authoritative Dify-Side Storage Model (`api` DB)

Dify `api/` holds single write ownership of cross-actor invocation edges between `Thread`s, `WorkflowRun`s, and external actors:

| Table (`api` DB) | Key Columns & Indexes | Responsibility |
| --- | --- | --- |
| `agent_actor_links` *(or `dify_actor_links`)* | `(parent_actor_kind, parent_actor_id, child_actor_kind, child_actor_id)` UNIQUE; `(tenant_id, parent_actor_id, status)`; `(tenant_id, child_actor_id, status)` | Records parent-child invocation edges across heterogeneous Dify actors (`thread` / `workflow_run` / `hitl`), `correlation_id`, `credit_pool_group_id` propagation metadata, and active/terminal edge state for cascading cancellation |

---

## 3. Interaction Contract with Clean `v3` Primitives

Moving `actor_links` back into Dify `api/` preserves every Layer 2 capability in [../evolution/02-workflow-bidirectional-actors.md](../evolution/02-workflow-bidirectional-actors.md) using only standard, host-agnostic `v3` interfaces:

| Orchestration Scenario | How Dify `api/` Drives Clean `v3` |
| --- | --- |
| **`spawn` (`WorkflowRun` spawns `Thread`, or `Thread` spawns `WorkflowRun`)** | 1. Dify `api/` writes the parent-child edge into `agent_actor_links` in `api` DB (propagating `credit_pool_group_id` when creating a child `ResourceGroup` via `POST /v3/resource-groups`);<br/>2. To exchange messages across actors/groups, Dify `api/` explicitly joins the participating `Thread` or `external_actor` as a writable `member` on the target `Channel` via `POST /v3/channels/{target_channel_id}/members`. |
| **`handoff` / terminal `report` (Child `Thread` -> Parent `WorkflowRun`)** | `v3` emits `Thread` lifecycle and callback events (`turn_ended`, `cancelled`, `archived`, `handoff`) through `ActorCallbackSink` (`POST /inner/api/agent/v3/actor-callbacks`) keyed by `(tenant_id, resource_group_id, channel_id, thread_id, correlation_id)`. Dify `api/` looks up the parent `WorkflowRun` in `agent_actor_links` / `agent_v3_sessions` and calls `enqueue_resume` on Graphon `ExternalWait`. |
| **Cascading `cancel` on `retire` or `cancel`** | - When Dify `api/` retires a parent `ResourceGroup` (`POST /v3/resource-groups/{id}/retire`) or cancels a parent `Thread`/`WorkflowRun`, `api/` queries active child edges in `agent_actor_links`:<br/>  - Child is a Kaly `Thread` -> calls `POST /v3/threads/{child_thread_id}/cancel(mode="force")`;<br/>  - Child is a Dify `WorkflowRun` -> aborts the `WorkflowRun` natively in `api/` (whose terminal hook independently calls `retire` on the child's `ResourceGroup`).<br/>- If a Kaly `Thread` is cancelled or archived independently, `v3` notifies `ActorCallbackSink`, allowing `api/` to cascade-cancel any active child `WorkflowRun`s recorded under that `thread_id`. |
| **Same-group Subagent (`Thread A` -> `Thread S`)** | Both live in the same `ResourceGroup` and communicate over a dedicated pairwise `Channel` (where `A` and `S` are writable `member`s with `auto_wake=true`). Messaging (`@to: channel:<C_sub>` / `reply_to(channel_id="<C_sub>", ...)`) and group-level `retire` work natively in Kaly with zero `actor_links`; if Dify wants single-Thread cancel of `A` to cascade to `S`, `api/` records `(thread:A -> thread:S)` in `agent_actor_links` (or cancels `S` explicitly). |
