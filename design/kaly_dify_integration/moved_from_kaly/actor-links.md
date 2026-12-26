# Moved from Kaly: `actor_links` (`ExecutionActor` Parent-Child Invocation Graph)

Back to Moved-from-Kaly Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Bidirectional Workflow Actors: [../evolution/02-workflow-bidirectional-actors.md](../evolution/02-workflow-bidirectional-actors.md) · Standalone Kaly Core: [../../kaly/01-runtime-and-storage.md](../../kaly/01-runtime-and-storage.md)

---

## 1. Why `actor_links` Lives Outside Kaly Core

Kaly intentionally performs **zero internal `Thread -> Thread` delivery and zero cross-engine orchestration** (**D3-A / LD-11**). Tracking `Thread <-> WorkflowRun` or parent `Thread <->` Subagent `Thread` edges inside Kaly PostgreSQL would split ownership across two databases (`DIFY-EXT-02`).

---

## 2. Authoritative Dify-Side Storage (`api` DB)

| Table (`api` DB) | Key Columns & Indexes | Responsibility |
| --- | --- | --- |
| `agent_actor_links` | `(parent_actor_kind, parent_actor_id, child_actor_kind, child_actor_id)` UNIQUE; `(tenant_id, parent_actor_id, status)`; `(tenant_id, child_actor_id, status)` | Records parent-child invocation edges across heterogeneous Dify actors (`thread` / `workflow_run` / `hitl`), `correlation_id`, host-side anti-loop budget propagation, and active/terminal edge state for cascading cancellation |

---

## 3. Interaction Contract with Clean Kaly Primitives

- **`spawn`**: Dify writes the parent-child edge into `agent_actor_links`, creates the child `Thread` (or `WorkflowRun`), and binds coordination `source_id` lines (e.g., `"workflow:<run_id>"` or `"subagent:<child_thread_id>"`) on the parent `Thread` via `POST /v3/threads/{id}/sources`.
- **`handoff` / `report`**: Kaly emits `reply_committed` and lifecycle events (`turn_ended`, `cancelled`, `interrupted`, `archived`) via `OutboundCallbackWorker` (`POST /inner/api/agent/v3/callbacks`). Dify looks up `agent_actor_links` to resume a paused `WorkflowRun` (`enqueue_resume`) or enqueue a report into the parent `Thread`'s inbox (`POST /v3/threads/{parent_id}/inbox`).
- **Cascading `cancel`**: When Dify cancels or retires a parent actor, it queries active child edges in `agent_actor_links` and issues `POST /v3/threads/{child_id}/cancel(mode="force")` for child Threads or native aborts for child `WorkflowRun`s.
