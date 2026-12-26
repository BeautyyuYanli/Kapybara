# Kaly Standalone Persistent Agent Runtime Architecture Overview (API v3)

Back to Global Overview: [../README.md](../README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md)

---

## 1. Product Positioning: Host-Agnostic Headless Persistent Agent Runtime

Kaly is an **independently runnable persistent agent runtime and orchestration engine** (`apps/kaly/`), comprising:
- **`apps/kaly/server`** (Python **FastAPI**, **SQLModel + Alembic**, **Redis/Valkey**, toolchain **`uv` + `pyrefly`**): runs independently in `MODE=gateway | worker | all` with its own dedicated PostgreSQL database and Redis instance, built by default on `pydantic-ai` with bridge support for external harnesses;
- **`packages/kaly-machine`** (pure **Go** library, zero forced binary name): reusable Machine-side runtime library (`tunnel`, `proxy`, optional `files` & `oar`, `Daemon`/`Run`, `GET /v1/capabilities`, `GET /v1/state`, `POST /v1/reset-ephemeral`) embedded into host-branded Machine executables (such as Kapy's `apps/kapy/daemon` -> `kapy daemon`) to terminate the Reverse-H2-over-WS transport tunnel, local TCP/UDS reverse proxy, optional `os.Root` workspace file endpoints, and optional OAR runner control;
- **Startup-configurable Outbound SPI Plugins**: at startup, `apps/kaly/server` selects an integration package implementing the 5 Outbound SPI `Protocol`s via `KALY_INTEGRATION` (built-in `standalone`, or any external host integration package installed in the environment). External applications connect to Kaly strictly as an **external HTTP + WebSocket service**.

> **Positioning Analogy**: An infrastructure-grade developer runtime (analogous to **Temporal + Fly Machines + Scoped Durable Message Bus** for the agent domain) -- capable of running standalone via `StandaloneAdapter` without any upper-layer platform, while also serving as the underlying engine for any external host control plane.

### 1.1 Core Capability Boundaries of the Standalone Kaly Runtime

- **What it fully owns**:
  - Dedicated PostgreSQL authoritative runtime state (18 core tables managed with SQLModel + independent Alembic migrations) and a dedicated Redis/Valkey real-time fan-out and wake-nudge channel;
  - Decoupled stateless Gateway and stateful Worker pool (PG `FOR UPDATE SKIP LOCKED` + `Lease/Fencing Token` single-writer mutual exclusion + Lease Reaper crash recovery);
  - Six domain-agnostic runtime primitives: **`ResourceGroup` / `Machine` / `Channel` / `Switchboard` (`Switchboard v1`) / `Thread` / `Checkpoint`**;
  - Standalone **`Switchboard v1`** `source_id`-isolated duplex Inbox/Reply & `Priority × Timeline` exchange framework (`low | normal | high` × `inbox_seq` / `due_at` deadline aging, causal prefix promotion, `DEFERRED` dual-timestamp headers, and harness-agnostic `SwitchboardEgressGate` via `@to: <source_id>`/`DONE` + `reply` + `deliver_draft`), decoupling `Thread` completely from `Channel` while supporting zero-`Channel` direct `Thread` operation;
  - Faithful, lossless per-`Thread` agent trajectory ledger (`kaly_thread_events` recording inputs, context injections, full model thinking/intermediate text/tool calls, full tool outputs & policy outcomes, held drafts, and committed replies across both `pydantic-ai` and `OAR`) paired with pragmatic best-effort `Checkpoint` rebuild;
  - Pluggable multi-backend `Machine` pool with transparent physical online/sleep state (generic capability-driven `OpenSolMachineRuntime` over `packages/opensol` supporting `managed | attached` ownership modes, honest 4 states, unified live `Fork` + pure logical `Snapshot`, Layer-1 bounded `keep_awake`, stable LLM tools + `<machine_state_update>` Prompt deltas, M:N mounting, Direct Machine API, and background GC; plus pluggable custom backends);
  - Standalone **Machine Reverse-H2 Transport** (`TransportTunnel` + Go `packages/kaly-machine` library embedded by host Machine executables), Streamable HTTP **MCP-over-Tunnel** (`/mcp/runtime` & `/mcp/ext/*`), and **OAR Machine-hosted execution** (`machine_local` Checkpoint locality);
  - Multiplexed Control Plane `WS /v3/stream`, full-duplex Member Plane `/v3/member/*` & `WS /v3/member/stream` (plus zero-delay Worker-owned signed webhooks via `MemberCallbackWorker` and standalone Python SDK `packages/kaly_member`), with lossless streaming replay and backpressure isolation;
  - Zero static-credentials-at-rest memory model and 5 pluggable outbound SPIs.
- **What it intentionally excludes (left entirely to external host applications)**:
  - End-user / account systems, caller isolation domains, product-level RBAC, and multi-client public authentication;
  - `Agent` asset catalogs, release/publish state machines, billing, RAG knowledge bases, and frontend UI;
  - Higher-level host business entities (applications, user-facing conversations, external workflow engines and cross-engine actor graphs, debug drafts, etc.).

### 1.2 Three Foundational Contracts Adopted from OAR (`botiverse/oar`)

Kaly does not bind to a specific OAR SDK for its core kernel, but adopts three foundational design principles battle-tested across multiple runtimes:

1. **Single ordered Record Stream**: Control commands and execution milestone facts share a monotonically increasing sequence number `seq`; state is derived deterministically by folding records, avoiding multiple drifting state machines.
2. **Unified `Switchboard v1` wake, `Priority × Timeline` scheduling, mid-turn `steer`, and `withdraw` semantics**: All inbound deliveries to an actor endpoint write durable `kaly_switchboard_inbox` rows (`endpoint_id`, `source_id`, `priority: low | normal | high`, `inbox_seq`, `due_at`); `high` wakes idle `Thread`s or steers mid-run at safe step boundaries (carrying its same-`source_id` causal prefix), `normal` wakes idle `Thread`s or queues cleanly for run boundaries, `low` wakes via `due_at` polling/deadline aging or drains sequentially post-run when due work is empty, and unconsumed rows can be withdrawn by `inbox_id` or `external_message_id`.
3. **Honest liveness and Resume/Replay separation**: `resume` restores model context, while `replay` replays persisted facts by `after_seq`; crashes, forced terminations, and lease expirations are recorded as explicit facts in the record stream, and tool outcomes are never fabricated.

---

## 2. Standalone Runtime Internal Architecture

```mermaid
flowchart TB
    Host["External Host Control Plane / Edge Gateway / External Member Clients<br/>(HTTP Control /v3/*, Member /v3/member/*, WS /v3/stream & WS /v3/member/stream)"]

    subgraph KALY["Kaly Standalone Runtime (apps/kaly/server)"]
        GW["kaly-gateway (MODE=gateway · Stateless · N Replicas)<br/>HTTP Control & Member API · Direct Machine Entry · WS /v3/stream & Full-Duplex WS /v3/member/stream<br/>PG after_seq/'unread' Replay + Redis Live Deduplicated Fan-Out"]
        PG[("Kaly PostgreSQL<br/>Dedicated DB/Schema (SQLModel + Alembic · 18 Tables)<br/>ResourceGroups · Machines · Snapshots · ThreadMachines(M:N)<br/>Channels · ChannelMembers(M:N) · ChannelMessages · MemberCallbacks<br/>SwitchboardEndpoints · SwitchboardSources · SwitchboardInbox · Threads · ThreadEvents · Checkpoints")]
        REDIS[("Kaly Redis / Valkey<br/>Real-Time Delta Pub/Sub · Wake/Callback-Wake/Steer/Cancel/Membership/Revocation Nudges")]
        WK["kaly-worker (MODE=worker · Execution Pool · M Replicas)<br/>SKIP LOCKED + Lease/Fencing · Thread Loop / OAR Driver · Switchboard v1 · MemberCallbackWorker<br/>SwitchboardEgressGate · ChannelSwitchboardAdapter · Reverse-H2 Transport & MCP Proxy · Reaper & GC"]
        MCH["Pluggable Machine Runtime Pool (Generic OpenSolMachineRuntime)<br/>Capability-Driven Managed & Attached OpenSOL Backends / Custom"]

        GW <--> PG
        GW <--> REDIS
        WK <--> PG
        WK <--> REDIS
        WK <--> MCH
    end

    SPI["5 Pluggable Outbound SPIs (Startup-configured KALY_INTEGRATION)<br/>1. AdmissionProvider  2. ModelGateway  3. ArtifactStore<br/>4. ActorCallbackSink & Tool Tunnel  5. TelemetrySink"]

    Host -- "Bearer API Token<br/>HTTP Control + WS /v3/stream" --> GW
    WK -- "Zero Static Credentials · Ephemeral In-Memory Injection Only" --> SPI
```

---

## 3. Documentation Guide (Module 1 & Module 2)

| Module | Document | Core Content |
| --- | --- | --- |
| **Module 1: Core Concepts** | [concepts.md](./concepts.md) | The 6 runtime primitives of the standalone Kaly product (`ResourceGroup` / `Machine` / `Channel` / `Switchboard` (`Switchboard v1`) / `Thread` / `Checkpoint`) + host external identifier conventions, ownership vs. reference/switchboard edges, three-stage lifecycle, and core invariants |
| **Module 2: Subsystem Architecture** | [01-runtime-and-storage.md](./01-runtime-and-storage.md) | `MODE=gateway\|worker\|all` process split, PG `SKIP LOCKED` + `Lease/Fencing Token`, `MemberCallbackWorker`, Lease Reaper, 18 core SQLModel/Alembic tables (including `kaly_switchboard_*`), three-stage lifecycle, and background GC |
| **Module 2: Subsystem Architecture** | [02-agent-loop.md](./02-agent-loop.md) | `Thread` (stable logical identity) vs. `Checkpoint / Harness Session` (disposable physical state), 4-state machine, `Switchboard v1` `Priority × Timeline` (`low \| normal \| high`) consumption & continuation loop, faithful `kaly_thread_events` agent trajectory ledger + `ToolEffect`, pragmatic best-effort `Checkpoint` rebuild, non-blocking waits + binary `allow \| deny` tool policies, Cancel/Steer, and Compaction |
| **Module 2: Subsystem Architecture** | [03-egress-and-messaging.md](./03-egress-and-messaging.md) | **`Switchboard v1`** (`SwitchboardEgressGate` `@to: <source_id>`/`DONE` + `reply(source_id, content, attachments?)` + `deliver_draft(draft_id, source_id)` + `SwitchboardReplySink`), external `Channel <-> Switchboard v1` adapter (`channel_switchboard` with `wake_priority` & `ambient_delivery`), faithful per-thread trajectory stream vs. pure homogeneous `Channel` bus, structured `to` + `reply_to` + `woken_members` GIN filtering, zero-delay signed `MemberCallbackWorker` webhooks, and optional anti-loop policies |
| **Module 2: Subsystem Architecture** | [04-machine-and-stub.md](./04-machine-and-stub.md) | `ResourceGroup` + logical `Machine` (`ownership_mode: managed \| attached`, 4 honest states), unified `sleep_behavior` & Layer-1 `keep_awake`, unified `Fork` + pure logical `Snapshot` (`ForkFidelity`), `Thread <-> Machine` M:N mounting within `namespace` with stable tools & `<machine_state_update>` Prompt deltas, layered `ArtifactStore` × OpenSOL `Connection.transfer` × daemon file transfer, and zero static-credentials-at-rest memory model |
| **Module 2: Product Boundary Contracts** | [05-interfaces.md](./05-interfaces.md) | Complete boundary of the standalone Kaly product: 6 inbound HTTP Control API groups (`ResourceGroup` / `Machine` / `Thread` / `Switchboard v1` / `Channel` / `Governance & Member Tokens`) + multiplexed `WS /v3/stream` + 5 pluggable outbound SPIs (`KALY_INTEGRATION`) + Host Control Plane vs. `Channel`-free Agent Runtime Tool surface (§4) + Channel Member Plane (`/v3/member/*`, full-duplex `WS /v3/member/stream`, zero-delay webhooks, and `packages/kaly_member` SDK, §5) |
| **Module 2: Transport, MCP & OAR** | [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) | Standalone Machine Reverse-H2 Transport (`TransportTunnel` + Go `packages/kaly-machine` library with `/v1/capabilities`, `/v1/state`, `/v1/reset-ephemeral`), Streamable HTTP MCP-over-Tunnel (`/mcp/runtime` & `/mcp/ext/*` with `ToolEffect` and binary `allow \| deny` tool policies), and OAR Machine-hosted execution (`machine_local` Checkpoint soft affinity `host_machine_id`) |
| **Module 2: Shared Integrations** | [07-machine-opensol-and-transport.md](./07-machine-opensol-and-transport.md) | Built-in host-agnostic implementations shared by all hosts: generic zero-hardcoding `OpenSolMachineRuntime` (three-part `MachineBackendProfile`, pooled `AsyncBackend`, capability projection, generalized Idle Stopper; upstream evolution in [../opensol/README.md](../opensol/README.md)) and modular Go library `packages/kaly-machine` (embedded into host binaries such as `apps/kapy/daemon`) |
| **Module 2: Shared SPIs** | [08-standalone-adapter-and-shared-plumbing.md](./08-standalone-adapter-and-shared-plumbing.md) | Shared SPI runtime plumbing (`/llm/*` proxy, cross-provider sanitizer, `/artifacts/*` proxy, callback outbox, OTel/Prometheus) and built-in reference `StandaloneAdapter` (`KALY_INTEGRATION=standalone`) |
