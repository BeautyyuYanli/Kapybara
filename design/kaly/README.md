# Kaly Standalone Foundational Agent Runtime Architecture Overview (API v3)

Back to Global Overview: [../README.md](../README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md)

---

## 1. Product Positioning: Independent, Reliable Foundational Agent Execution Service

Kaly (`apps/kaly/server`) is a **host-agnostic, independently runnable persistent Agent execution runtime** built with Python **FastAPI**, **SQLModel + Alembic**, **PostgreSQL**, **Redis/Valkey**, **`pydantic-ai`**, and **`packages/opensol`** (toolchain **`uv` + `pyrefly`**):

- Runs independently in `MODE=gateway | worker | all` against its own dedicated PostgreSQL logical database (`kaly`, 13 tables) and Redis/Valkey instance;
- Exposes a strongly typed **HTTP Control API (`/v3/*`)**, standard **Server-Sent Events (`GET /v3/threads/{id}/stream`)**, and **durable signed outbound Webhook callbacks** (`kaly_outbound_deliveries`);
- Integrates out of the box with any external host application via **config-driven built-in adapters** (`HttpAdmissionProvider`, `WebhookActorCallbackSink`, `DirectModelGateway`, `S3/LocalFsArtifactStore`, `OtelTelemetrySink`) with zero required host plugin packages, while retaining an optional Python entry-point SPI (`KALY_INTEGRATION`) for deep custom platform adapters.

> **Positioning Analogy**: An infrastructure-grade foundational agent runtime (analogous to **Temporal + Fly Machines + Per-Agent Duplex Mailbox**) — focused strictly on reliable persistent execution, prioritized multi-source I/O, and logical sandbox governance, while leaving chat rooms, user accounts, RBAC, and multi-agent choreography to host applications.

### 1.1 Included Core Capabilities vs. Explicitly Excluded Concerns

- **What Kaly owns**:
  - Dedicated PostgreSQL authoritative runtime state (**13 core tables** managed with SQLModel + independent Alembic migrations) and Redis/Valkey solely for lightweight wake/control nudges and live SSE fan-out (**never RPC**);
  - Decoupled stateless Gateway (with direct OpenSOL Machine connectivity — zero Redis RPC) and portless Worker pool (`PG FOR UPDATE SKIP LOCKED` + `Lease/Fencing Token` + Lease Reaper + Generalized Idle Stopper + Stage-2/3 GC);
  - Four domain-agnostic runtime primitives: **`ResourceGroup` / `Machine` (+ `Snapshot`) / `Thread` (with integrated `Switchboard`) / `Checkpoint`**;
  - **`Thread`-integrated `Switchboard`** (`source_id`-isolated prioritized `low | normal | high` inbox with stable external protocol boundary for future scheduling evolution, committed-only `reply_committed` egress, and durable `OutboundCallbackWorker` webhook delivery);
  - **Scheme-2 streaming**: Switchboard delivers complete committed replies only, while token deltas (`thinking | text`) flow as read-only `Thread`-level SSE observation frames per `(turn_id, step)` with zero `SourceStreamFilter`/`StagedDraft`/`reset_draft` state machines;
  - Faithful, lossless per-`Thread` trajectory ledger (`kaly_thread_events`) + two-phase `kaly_tool_effects` + lightweight `control_plane`-only `Checkpoint`s (crash repair, cross-provider sanitization, `TieredCompaction`, and lightweight summary-seeded `reset-context`);
  - Generic Tier-1 **`OpenSolMachineRuntime`** over `packages/opensol` (`managed | attached`, 4 honest states, M:N mounting, `sleep_behavior` + Layer-1 `keep_awake` + Idle Stopper, unified live `Fork` + pure logical `Snapshot` with `ForkFidelity`, frozen LLM `tools` + `<machine_state_update>` Prompt deltas, and 2-layer `ArtifactStore` × `Connection.transfer` file transfer);
  - Zero static credentials at rest + wake/renewal `AdmissionProvider` + direct Worker-side MCP clients.
- **What Kaly intentionally excludes**:
  - **Multi-party chat rooms / `Channel`s, Member Plane (`/v3/member/*`, `WS /v3/member/stream`, `kmt_v1.*`, `packages/kaly_member`), `@` routing, and multi-agent anti-loop credit buckets** — owned strictly by host applications (e.g., Kapy, Dify, or IM connectors);
  - **Internal `Thread <-> Thread` delivery and Subagent/Workflow orchestration** — hosts orchestrate multi-agent topologies externally via tools/callbacks;
  - **User/account systems, `CallerScope`, product RBAC, Agent asset catalogs, release pinning policies, billing, and frontend UI**;
  - **Tier-2 Machine-hosted external harnesses (OAR / `@botiverse/oar`), Reverse-H2-over-WS transport, Go guest daemons (`packages/kaly-machine` / `apps/kapy/daemon`), and `packages/mcp_gateway`** — deferred out of the v3 core baseline.

### 1.2 Three Core Reliability Principles

1. **Single ordered durable record stream**: Execution milestones, tool calls/results, committed replies, and control facts share a strictly monotonic `seq` per `Thread` in `kaly_thread_events`; SSE `after_seq` / `Last-Event-ID` replays losslessly without split-brain collectors.
2. **Unified non-blocking Switchboard mailbox**: All inbound deliveries to a `Thread` land durably in `kaly_switchboard_inbox` (`source_id`, `priority: low | normal | high`, `inbox_seq`, `arrived_at`, `idempotency_key`, `external_message_id`), supporting immediate `high` mid-run `steer`, non-preemptive `normal` queueing, `low` background drain / explicit `poll`, and pre-consumption `withdraw`.
3. **Honest liveness and crash facts**: Lease expirations, forced cancellations, and in-flight tool calls (`ToolEffect(status="started")`) are recorded objectively as facts — outcomes are never fabricated, and physical `Machine` hibernation remains transparent to callers.

---

## 2. Standalone Runtime Internal Architecture

```mermaid
flowchart TB
    Host["External Host Control Plane / Orchestrator<br/>(HTTP /v3/*, SSE GET /v3/threads/{id}/stream, Webhook Receiver)"]

    subgraph KALY["Kaly Standalone Runtime (apps/kaly/server · API v3)"]
        GW["kaly-gateway (MODE=gateway · Stateless · N Replicas)<br/>HTTP Control API (/v3/*) · Direct OpenSOL Machine Ops (Zero Redis RPC)<br/>SSE GET /v3/threads/{id}/stream (PG after_seq Replay + Redis Live Fan-Out)"]
        PG[("Kaly PostgreSQL Logical DB (13 Tables · Independent Alembic)<br/>ResourceGroups · Machines · Snapshots · ThreadMachines (M:N)<br/>Threads · SwitchboardSources · SwitchboardInbox · ControlSignals<br/>ThreadEvents · Checkpoints · ToolEffects · OutboundDeliveries · Tombstones")]
        REDIS[("Kaly Redis / Valkey<br/>Lightweight Wake/Control Nudges & Live SSE Fan-Out ONLY")]
        WK["kaly-worker (MODE=worker · Zero Inbound Ports · M Replicas)<br/>SKIP LOCKED + Lease/Fencing · pydantic-ai Loop · Switchboard Scheduler<br/>OutboundCallbackWorker · OpenSolMachineRuntime · Reaper · Idle Stopper · GC"]
        MCH["Tier-1 OpenSOL Runtime (packages/opensol)<br/>Managed & Attached Backends · Layer 1/2/3 Primitives"]

        GW <--> PG
        GW <--> REDIS
        GW --> MCH
        WK <--> PG
        WK <--> REDIS
        WK --> MCH
    end

    OUT["Outbound Integration (Config-Driven Built-In Defaults or Optional Python SPI)<br/>HttpAdmissionProvider · WebhookActorCallbackSink · DirectModelGateway · ArtifactStore · OtelTelemetrySink"]

    Host -- "Bearer API Token<br/>HTTP /v3/* + SSE" --> GW
    WK -- "Zero Static Credentials · Ephemeral In-Memory Injection Only" --> OUT
```

---

## 3. Documentation Guide

| Document | Core Content |
| --- | --- |
| [concepts.md](./concepts.md) | Four runtime primitives (`ResourceGroup`, `Machine` + `Snapshot`, `Thread` with integrated `Switchboard`, `Checkpoint`), ownership vs. mount edges, 3-stage lifecycle, and core invariants |
| [01-runtime-and-storage.md](./01-runtime-and-storage.md) | `MODE=gateway\|worker\|all` split (Gateway direct OpenSOL access, zero Redis RPC), PG `SKIP LOCKED` + `Lease/Fencing`, `OutboundCallbackWorker`, Lease Reaper, Idle Stopper, 13 PostgreSQL tables, and 3-stage GC |
| [02-agent-loop.md](./02-agent-loop.md) | `pydantic-ai` single-thread Agent Loop, 4-state machine, simplified Switchboard scheduling with stable external protocol boundary, faithful `kaly_thread_events` + `ToolEffect`, lightweight `control_plane` `Checkpoint` & `reset-context`, non-blocking waits, binary `allow \| deny` tool policies, dual-mode `cancel`, and `TieredCompaction` |
| [03-switchboard-and-streaming.md](./03-switchboard-and-streaming.md) | `Thread`-integrated Switchboard I/O, Scheme-2 streaming (committed `reply_committed` vs. read-only `Thread` `delta` observation), Write-Ahead Durable Log + SSE Live Fan-Out, and durable `OutboundCallbackWorker` |
| [04-machine-and-sandbox.md](./04-machine-and-sandbox.md) | `ResourceGroup` + logical `Machine` (`managed \| attached`, 4 honest states), `sleep_behavior` & Layer-1 `keep_awake`, unified live `Fork` + pure logical `Snapshot` (`ForkFidelity`), M:N mounting with frozen LLM `tools` + `<machine_state_update>` Prompt deltas, 2-layer file transfer (`ArtifactStore` × OpenSOL `Connection.transfer`), and zero-static-credentials memory model |
| [05-interfaces.md](./05-interfaces.md) | Complete API v3 boundary: 4 HTTP control groups (`ResourceGroup`, `Machine`, `Thread + Switchboard`, `Governance`), standard SSE `GET /v3/threads/{id}/stream`, built-in HTTP/Webhook + optional Python SPIs, and Agent runtime tools |
| [06-opensol-machine-runtime.md](./06-opensol-machine-runtime.md) | Generic zero-hardcoding Tier-1 `OpenSolMachineRuntime` over `packages/opensol`: orthogonal `MachineBackendProfile`, pooled `AsyncBackend`, predicate-driven lifecycle, capability projection, Idle Stopper, and 2-layer file routing |
| [07-adapters-and-shared-plumbing.md](./07-adapters-and-shared-plumbing.md) | Shared runtime plumbing + built-in config-driven adapters (`HttpAdmissionProvider`, `FileAdmissionProvider`, `WebhookActorCallbackSink`, `DirectModelGateway`, `S3/LocalFsArtifactStore`, `OtelTelemetrySink`) and optional Python `KALY_INTEGRATION` loader |
