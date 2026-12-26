# Kaly (API v3) & Host Integrations Architecture Design Overview

> **Status**: Simplified architecture baseline (**LD-1 ~ LD-13** aligned; focused on Kaly as an independent, reliable foundational Agent execution service).
>
> **Document Organization (4 Domains)**: This design suite cleanly separates **OpenSOL (`opensol/`)** as the 3-layer infrastructure primitive layer and **Kaly (API v3) as a host-agnostic standalone foundational Agent runtime (`kaly/`)** from host applications (**Kapy** in `kapy/`, **Dify** reference integration in `kaly_dify_integration/`):
> 1. **Domain 1 — Kaly Core Concepts**: [kaly/concepts.md](./kaly/concepts.md) — Core primitives, ownership, and lifecycle of the standalone Kaly runtime (API v3)
> 2. **Domain 2 — Kaly Architecture & Contracts**: [kaly/](./kaly/README.md) (`01`–`07`) — Process split, PostgreSQL authoritative state (13 tables), `pydantic-ai` Agent Loop, integrated `Switchboard` I/O & Scheme-2 streaming, durable outbound callback outbox, OpenSOL Tier-1 `Machine` runtime, standard HTTP/SSE contracts, and config-driven HTTP/Webhook + optional Python SPI adapters
> 3. **Domain 3 — OpenSOL Primitive Layer**: [opensol/README.md](./opensol/README.md) — `packages/opensol` 3-layer Rust + PyO3 primitive layer (`SandboxManager` / `Connection` / `ProcessManager`), honest capability contract, and extensions (**O1–O6**)
> 4. **Domain 4 — Host Applications & Integrations**:
>    - **Kapy** ([kapy/README.md](./kapy/README.md)) — Reference full-stack Web app (`FastAPI` + `Vue 3`) owning its own Rooms/Messages/Agents in a separate logical DB on a shared PostgreSQL instance and integrating with Kaly purely over HTTP `/v3/*`, SSE, and built-in HTTP Admission/Callback webhooks
>    - **Dify Reference Integration** ([kaly_dify_integration/README.md](./kaly_dify_integration/README.md)) — Architectural reference for integrating Dify (Layer 1 Foundation & Layer 2 Evolution) on top of Kaly's foundational runtime

---

## 1. Evolution Goals and Standalone Product Boundaries

**Kaly** (API v3) is built on `pydantic-ai` as an **independent, reliable foundational persistent Agent execution service**:

> **A Standalone Foundational Persistent Agent Runtime**: decoupled Gateway and Worker processes (zero Redis RPC), dedicated PostgreSQL logical database (13 clean tables), single-writer `Lease + Fencing Token` execution, faithful `kaly_thread_events` trajectory ledger with lightweight `control_plane`-only `Checkpoint`s, fully non-blocking async wait & wake, **`Thread`-integrated `Switchboard`** (`source_id`-isolated prioritized Inbox + committed-only Reply delivery + durable Outbox), read-only `Thread`-level SSE observation streaming (`replay_event -> replay_end -> live_event + delta`), flat `ResourceGroup` lifecycle fate-sharing, and capability-driven Tier-1 OpenSOL logical `Machine`s (`managed | attached`, M:N mounting, unified `Fork` + `Snapshot`, `keep_awake`, and 2-layer file transfer).

Kaly **intentionally excludes** multi-party chat rooms / `Channel`s, user/account/RBAC systems, multi-agent routing & anti-loop policies, subagent orchestration, and machine-hosted Tier-2 harnesses (OAR / Reverse-H2 / guest Go daemons are deferred out of the v3 core baseline). Hosts own their own Conversations/Rooms, Chat History, Mentions, and Subagent/Workflow orchestration, integrating with Kaly by default via **zero-plugin HTTP Admission + signed Webhook callbacks** (with optional Python entry-point SPIs for deep custom hosts).

---

## 2. End-to-End Global Architecture

```mermaid
flowchart TB
    subgraph HostSide["Host Applications (Kapy / Dify / Custom Orchestrators)"]
        UI["Frontend / External Clients"]
        HOST["Host Backend (Owns Auth, RBAC, Rooms, Chat History, Routing & Anti-Loop)<br/>• Calls Kaly HTTP /v3/* & SSE GET /v3/threads/{id}/stream<br/>• Serves POST /internal/kaly/wake-admission & POST /internal/kaly/callbacks"]
        HOSTDB[("Host Logical DB<br/>(Shared PG Instance · Separate DB)")]
        UI <--> HOST
        HOST <--> HOSTDB
    end

    subgraph KalyService["Kaly Standalone Foundational Agent Runtime (apps/kaly/server · API v3)"]
        GW["kaly-gateway (MODE=gateway · Stateless · N Replicas)<br/>HTTP Control API (/v3/*) · Direct OpenSOL Machine API (Zero Redis RPC)<br/>SSE GET /v3/threads/{id}/stream (PG after_seq Replay + Redis Live Fan-Out)"]
        PG[("Kaly PostgreSQL Logical DB (13 Tables · Independent Alembic)<br/>ResourceGroups · Machines · Snapshots · ThreadMachines (M:N)<br/>Threads (integrated Switchboard) · SwitchboardSources · SwitchboardInbox<br/>ControlSignals · ThreadEvents · Checkpoints · ToolEffects<br/>OutboundDeliveries · Tombstones")]
        REDIS[("Kaly Redis / Valkey<br/>Lightweight Wake/Control Nudges & Live SSE Fan-Out ONLY (Zero RPC)")]
        WK["kaly-worker (MODE=worker · Zero Inbound Ports · M Replicas)<br/>SKIP LOCKED + Lease/Fencing · pydantic-ai Loop · Switchboard Scheduler<br/>OutboundCallbackWorker · OpenSOL Runtime · Lease Reaper · Idle Stopper · GC"]
        OSOL["packages/opensol (Tier-1 Rust + PyO3)<br/>Layer 1 SandboxManager · Layer 2 Connection (+transfer) · Layer 3 ProcessManager"]

        GW <--> PG
        GW <--> REDIS
        GW --> OSOL
        WK <--> PG
        WK <--> REDIS
        WK --> OSOL
    end

    HOST -- "HTTP /v3/* & SSE<br/>Authorization: Bearer KALY_API_TOKEN" --> GW
    WK -- "Built-in HTTP Admission + Signed Webhook Outbox<br/>(or Optional Python Entry-Point SPI)" --> HOST
```

---

## 3. Responsibility Boundary Matrix

| Responsibility Area | Kaly Standalone Runtime (`apps/kaly/server`) Owns | Host Application (`apps/kapy/`, Dify, or Custom) Owns |
| --- | --- | --- |
| **Core Primitives** | 4 foundational primitives: `ResourceGroup` / `Machine` (+ `Snapshot`) / `Thread` (with integrated `Switchboard` sources & inbox) / `Checkpoint` ([kaly/concepts.md](./kaly/concepts.md)) | Users, Auth/RBAC, `CallerScope`, `Agent` catalogs, multi-party `Room`s / `Conversation`s, chat history, member rosters, `@` routing, subagent/workflow graphs, and multi-agent anti-loop |
| **Storage Source of Truth** | Dedicated PostgreSQL logical DB (`kaly`, 13 tables, independent Alembic): execution state, Switchboard inbox, faithful `kaly_thread_events` trajectory, `control_plane` Checkpoints, `ToolEffect`s, `Machine`s/`Snapshot`s, durable `kaly_outbound_deliveries` outbox, and `Tombstone`s | Dedicated host logical DB (e.g., `kapy` on the same PG instance; zero cross-DB joins): business entities, room/conversation message history, agent/provider/machine profiles, and billing/audit views |
| **Messaging & Streaming** | `Thread`-integrated `Switchboard` (`source_id`-isolated prioritized `low \| normal \| high` inbox, committed-only `reply_committed`), read-only `Thread`-level SSE observation stream (`GET /v3/threads/{id}/stream` with `after_seq`/`Last-Event-ID` & optional `delta` frames), and durable PG `SKIP LOCKED` `OutboundCallbackWorker` | Room message persistence (idempotently ingesting `reply_committed` webhooks or SSE cursors), multi-agent fan-out, external IM connectors (Slack/Lark/Web), and user-facing SSE/WS edge termination |
| **Execution & Machines** | `pydantic-ai` persistent Agent Loop, two-phase `ToolEffect`s, binary `allow \| deny` tool policies, direct Worker-side MCP clients, Tier-1 `OpenSolMachineRuntime` (`managed \| attached`, `Fork`/`Snapshot`, `keep_awake`, Idle Stopper, frozen LLM tools + `<machine_state_update>` deltas, 2-layer `ArtifactStore` × `Connection.transfer` files) | Choosing when to create/mount/fork/snapshot/retire `ResourceGroup`s, `Thread`s, and `Machine`s; supplying `MachineBackendProfile` & short-lived credentials at wake time |
| **Credentials & Integration** | Zero static credentials at rest; built-in config-driven `HttpAdmissionProvider`, `WebhookActorCallbackSink`, `DirectModelGateway`, `S3/LocalFsArtifactStore`, and `OtelTelemetrySink`, plus optional Python `KALY_INTEGRATION` SPI hook | Credential vault, live authorization checks on `/wake-admission`, real-time revocation push (`POST /v3/revocations`), and optional custom Python SPI plugin for deep platform integration |

---

## 4. Document Navigation

### Global Decision & Risk Ledger

| Document | Contents |
| --- | --- |
| [decisions.md](./decisions.md) | Register of key architectural risks (**R1–R8**) and locked decisions (**LD-1 ~ LD-13**) aligned to the simplified foundational runtime baseline |

### Domain 1 & 2: Kaly Standalone Foundational Agent Runtime (`design/kaly/`)

| Document | Core Contents |
| --- | --- |
| [kaly/README.md](./kaly/README.md) | Foundational Agent runtime positioning, included vs. explicitly excluded concerns, and internal architecture |
| [kaly/concepts.md](./kaly/concepts.md) | Four core runtime primitives (`ResourceGroup`, `Machine` + `Snapshot`, `Thread` with integrated `Switchboard`, `Checkpoint`), ownership vs. mount edges, 3-stage lifecycle, and core invariants |
| [kaly/01-runtime-and-storage.md](./kaly/01-runtime-and-storage.md) | `MODE=gateway\|worker\|all` split (Gateway direct OpenSOL access, zero Redis RPC), PG `SKIP LOCKED` + `Lease/Fencing`, `OutboundCallbackWorker`, Lease Reaper, Idle Stopper, 13 core tables, and 3-stage GC |
| [kaly/02-agent-loop.md](./kaly/02-agent-loop.md) | `pydantic-ai` single-thread loop, 4-state machine, simplified Switchboard scheduling with stable external protocol boundary, faithful `kaly_thread_events`, lightweight `control_plane` `Checkpoint` & `reset-context`, non-blocking waits, binary `allow \| deny` tool policy, dual-mode `cancel`, and `TieredCompaction` |
| [kaly/03-switchboard-and-streaming.md](./kaly/03-switchboard-and-streaming.md) | `Thread`-integrated Switchboard I/O, Scheme-2 streaming (`reply_committed` vs. read-only `Thread` `delta` observation), Write-Ahead Durable Log + SSE Live Fan-Out, and durable `OutboundCallbackWorker` |
| [kaly/04-machine-and-sandbox.md](./kaly/04-machine-and-sandbox.md) | `ResourceGroup` + logical `Machine` (`managed \| attached`, 4 honest states), `sleep_behavior` & Layer-1 `keep_awake`, unified live `Fork` + pure logical `Snapshot` (`ForkFidelity`), M:N mounting with frozen LLM `tools` + `<machine_state_update>` Prompt deltas, 2-layer file transfer (`ArtifactStore` × OpenSOL `Connection.transfer`), and zero-static-credentials model |
| [kaly/05-interfaces.md](./kaly/05-interfaces.md) | Complete standalone API v3 contract: 4 HTTP control groups (`ResourceGroup`, `Machine`, `Thread + Switchboard`, `Governance`), standard SSE `GET /v3/threads/{id}/stream`, built-in HTTP/Webhook + optional Python SPIs, and Agent runtime tools |
| [kaly/06-opensol-machine-runtime.md](./kaly/06-opensol-machine-runtime.md) | Generic zero-hardcoding Tier-1 `OpenSolMachineRuntime` over `packages/opensol`: orthogonal `MachineBackendProfile`, pooled `AsyncBackend`, predicate-driven lifecycle, capability projection, Idle Stopper, and 2-layer file routing |
| [kaly/07-adapters-and-shared-plumbing.md](./kaly/07-adapters-and-shared-plumbing.md) | Shared runtime plumbing + built-in config-driven adapters (`HttpAdmissionProvider`, `FileAdmissionProvider`, `WebhookActorCallbackSink`, `DirectModelGateway`, `S3/LocalFsArtifactStore`, `OtelTelemetrySink`) and optional Python SPI loader |

### Domain 3: OpenSOL Primitive Layer (`design/opensol/`)

| Document | Core Contents |
| --- | --- |
| [opensol/README.md](./opensol/README.md) | Strictly 3-layer Rust + PyO3 primitive layer (`SandboxManager` / `Connection` / `ProcessManager`), honest capability contract, extensions (**O1–O6**), and explicit non-goals |

### Domain 4: Host Applications (`design/kapy/` & `design/kaly_dify_integration/`)

| Document | Core Contents |
| --- | --- |
| [kapy/README.md](./kapy/README.md) | Kapy full-stack Web app (`apps/kapy/backend` + `apps/kapy/frontend`) owning Rooms/Messages/Agents in the `kapy` DB (shared PG instance) and connecting to Kaly over HTTP + SSE + built-in webhooks |
| [kapy/01-backend-and-storage.md](./kapy/01-backend-and-storage.md) | Kapy FastAPI backend, Room/Message storage & host-side multi-agent routing, Kaly HTTP/SSE client, `/internal/kaly/wake-admission`, and `/internal/kaly/callbacks` |
| [kapy/02-vue-frontend.md](./kapy/02-vue-frontend.md) | Kapy Vue 3 SPA presenting product-level Rooms, Agent Activity drawer, Machines panel, and Settings over native SSE |
| [kaly_dify_integration/README.md](./kaly_dify_integration/README.md) | Reference architecture for integrating Dify (Layer 1 Foundation & Layer 2 Evolution) with Kaly's foundational runtime |
