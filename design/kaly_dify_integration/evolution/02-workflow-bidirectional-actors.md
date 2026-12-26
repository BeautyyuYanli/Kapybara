# Layer 2 (02): Asynchronous Workflows and Unified `ExecutionActor` Bidirectional Coordination

Back to Overview: [../../README.md](../../README.md) · Layer 2 Overview: [./README.md](./README.md) · Layer 1 Storage Mapping: [../foundation/02-existing-products-and-storage.md](../foundation/02-existing-products-and-storage.md) · Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-2 / LD-3 / LD-11 / LD-12**)

---

## 1. Objective: Deadlock-Free Asynchronous Agent <-> Workflow & Subagent Coordination

Because Kaly keeps all cross-Thread and Workflow orchestration strictly outside Kaly core (**D3-A / LD-11**), Dify `api/` unifies nested Subagents (`Thread`), `WorkflowRun`s, and conversational HITL under one 5-primitive **`ExecutionActor`** protocol (`spawn`, `handoff`, `resume`, `report`, `cancel`) tracked in Dify's `agent_actor_links` table ([../moved_from_kaly/actor-links.md](../moved_from_kaly/actor-links.md)):

- **Kaly Switchboard mapping**: Every workflow or subagent coordination line binds as an isolated `source_id` on the parent `Thread` (e.g., `source_id = "workflow:wf_run_9"` or `"subagent:th_child"`).
- **Non-blocking `ToolReturn` (LD-2)**: Host tools (`spawn_workflow`, `resume_workflow`, `spawn_subagent`) close immediately returning an `actor_id` handle; the `Thread` transitions cleanly to `idle` and wakes via `POST /v3/threads/{parent_id}/inbox` whenever a `handoff` or terminal `report` arrives.

---

## 2. Deadlock-Free Bidirectional Agent <-> Workflow Loop

```mermaid
sequenceDiagram
    participant U as User
    participant API as Dify API / Graphon (api/)
    participant Kaly as Kaly Runtime (kaly-gateway & kaly-worker)
    participant WF as Child WorkflowRun

    U->>API: Send message ("Start procurement approval workflow")
    API->>Kaly: POST /v3/threads/{A}/inbox (source_id="room:R1")
    Kaly->>API: Tool call: spawn_workflow(wf_id)
    API->>WF: Start WorkflowRun (wf_run_9) & record agent_actor_links
    API-->>Kaly: Closed ToolReturn {status: "dispatched", actor_id: "workflow_run:wf_run_9"}
    Kaly->>API: Outbox callback: reply_committed(source_id="room:R1", "Started wf_run_9...")
    Note over Kaly: Thread A releases lease -> idle

    Note over WF: Hits ExternalWait / HITL pause node -> WorkflowPause(p_77)
    WF->>API: PauseRequestedEvent
    API->>Kaly: POST /v3/threads/{A}/inbox (source_id="workflow:wf_run_9", pause_token="p_77")
    Kaly->>API: Tool call: resume_workflow(wf_run_9, pause_token="p_77", payload={...})
    API->>WF: CAS-claim WorkflowPause -> enqueue_resume
    API-->>Kaly: Closed ToolReturn {status: "resumed"}

    WF->>API: GraphRunSucceededEvent(outputs={...})
    API->>Kaly: POST /v3/threads/{A}/inbox (source_id="workflow:wf_run_9", outcome="succeeded", outputs)
    Kaly->>API: Outbox callback: reply_committed(source_id="room:R1", "Workflow completed...")
```

---

## 3. Four Workflow / Chatflow Host Lifecycle Boundaries (LD-12)

1. **Standard Workflow / Trigger / Pipeline**: `1 WorkflowRun = 1 ResourceGroup`. Never `retire` while `PAUSED` (`ExternalWait` / `HITL`). On terminal state (`Succeeded / PartialSucceeded / Failed / Aborted`) or manual Stop while `PAUSED`, call `POST /v3/resource-groups/{id}/retire`.
2. **Chatflow (`ADVANCED_CHAT`)**: `1 Conversation = 1 ResourceGroup`. `continue_agent_session=True` reuses persistent `Thread` + `Machine`; `continue_agent_session=False` archives its ephemeral per-turn `Thread` via `POST /v3/threads/{id}/archive(retire_exclusive_machines=true)` when that Run finishes without retiring the Conversation group.
3. **Nested `Workflow-as-Tool`**: Owns an independent flat `ResourceGroup` per child `WorkflowRun`. Parent-to-child cascading cancellation is driven by Dify's `agent_actor_links`; Dify propagates its host-side anti-loop budget across `agent_actor_links` cleanly outside Kaly.
4. **External Resident Agents**: Delivering a notification to a pre-existing resident Agent's `Thread` never alters or retires that resident Agent's own `ResourceGroup`.

---

## 4. Key `api/` Integration Points

- **`DifyAgentNode` (`Graphon ExternalWait`)**: Creates/resolves `ResourceGroup` + `Thread`, posts task to `POST /v3/threads/{id}/inbox(source_id="workflow:<run_id>")`, emits `PauseRequestedEvent(ExternalWait)` to release Celery workers immediately.
- **Async `spawn_workflow` / `resume_workflow` tools**: Exposed to Agents via Dify's tool/MCP layer with live `PersonalAccessTokenPolicy` and cross-App authorization checks.
- **`POST /inner/api/agent/v3/callbacks` (receiving Kaly `OutboundCallbackWorker`)**: Idempotently consumes `reply_committed` and terminal `turn_ended`/`cancelled`/`interrupted` deliveries by `X-Kaly-Event-Id`, CAS-claims the matching `WorkflowPause`, and calls `enqueue_resume`.
