# Dify Integration Layer 2 (Evolution): Product-Layer Iteration for Native Async Kaly Capabilities

Back to Overview: [../../README.md](../../README.md) · Dify Integration Overview: [../README.md](../README.md) · Layer 1 (Foundation): [../foundation/README.md](../foundation/README.md) · Standalone Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Decision Ledger: [../../decisions.md](../../decisions.md)

---

## 1. Layer 2 Objectives

Building on [Layer 1 (Foundation)](../foundation/README.md), Layer 2 iterates Dify's product surfaces and workflow engine to unlock native asynchronous Kaly capabilities while keeping all chat-room, multi-agent routing, and orchestration state inside Dify `api/`:

1. **Real-time async collaboration workbench**: Replace synchronous single-turn SSE bridges with fast idempotent HTTP writes + persistent SSE streaming, exposing `Agent` / Dify `Room` / `Participant` / `Machine`, mid-turn `steer` (`priority="high"`), `withdraw`, dual-mode `cancel`, conversational HITL, `compact`, and `reset-context`;
2. **Dify-owned Multi-Agent `ROOM`s**: Store room rosters, messages, `@AgentName` resolution, and anti-loop rules (`max_hops`, credit budgets, emergency pause) strictly in Dify `api/`, dispatching to Kaly `Thread`s via `POST /v3/threads/{id}/inbox(source_id="room:<id>")` and ingesting replies durably via Kaly's `OutboundCallbackWorker`;
3. **Bidirectional asynchronous Agent <-> Workflow coordination**: Upgrade `DifyAgentNode` to Graphon `ExternalWait` (releasing Celery workers) and replace synchronous `WorkflowTool` with asynchronous `spawn_workflow`/`resume_workflow`;
4. **OpenAPI v3 & direct managed `Machine` experience**: Close `/openapi/v1` `AppMode.AGENT` and PAT model gaps and expose direct Tier-1 OpenSOL `Machine` control + future `CALLER_SCOPE` persistent `Machine`s.

---

## 2. Document Inventory

| Document | Core Scope | Related Decisions |
| --- | --- | --- |
| [01-product-concepts-and-workbench.md](./01-product-concepts-and-workbench.md) | Product concept folding (`Agent` / Dify `Room` / `Participant` / `Machine`), real-time async workbench, and Dify-owned Multi-Agent `ROOM` routing & anti-loop | **LD-1 / LD-2 / LD-3 / LD-10 / LD-11** |
| [02-workflow-bidirectional-actors.md](./02-workflow-bidirectional-actors.md) | Unified `ExecutionActor` 5 primitives, deadlock-free bidirectional Agent <-> Workflow suspension over Kaly Switchboard + `OutboundCallbackWorker`, and 4 Workflow/Chatflow host boundaries | **LD-2 / LD-11 / LD-12** |
| [03-openapi-and-persistent-machines.md](./03-openapi-and-persistent-machines.md) | `/openapi/v1` `AppMode.AGENT` & PAT extensions, direct managed `Machine` experience, and future `CALLER_SCOPE` persistent `Machine`s + unified `Agent` Memory | **LD-7 / LD-8 / LD-12** |
