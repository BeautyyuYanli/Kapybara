# Kaly (API v3) & Host Integrations Architecture Design Overview

> **Status**: Architecture freeze draft (all 13 core decisions **LD-1 ~ LD-13** are locked; OpenAPI / WS schemas and PostgreSQL DDL to be detailed next)
>
> **Document Organization (5 Domains)**: This design suite cleanly separates **OpenSOL (`opensol/`)** as the 3-layer infrastructure primitive layer and **Kaly (API v3) as a host-agnostic standalone runtime product (`kaly/`)** from host integrations (**Dify** in `kaly_dify_integration/`, **Kapy SPI** in `kaly_kapy_integration/`, and **Kapy App** in `kapy/`). Dify integration is further divided into **Layer 1 (Foundation) — product unchanged, all existing products running on the Kaly runtime (`foundation/`)** and **Layer 2 (Evolution) — iterating Dify products for native Kaly capabilities (`evolution/`)**, forming four core architecture modules plus the OpenSOL primitive spec:
> 1. **Module 1**: [kaly/concepts.md](./kaly/concepts.md) — Core concepts, ownership, and lifecycle of the standalone Kaly product (API v3)
> 2. **Module 2**: [kaly/](./kaly/README.md) (`01`–`08`) — Architecture, interfaces, standalone Reverse-H2 transport, MCP-over-Tunnel, OAR execution, generic `OpenSolMachineRuntime`, modular Go `packages/kaly-machine` library, and shared SPI plumbing of the standalone Kaly product (API v3)
> 3. **Module 3**: [kaly_dify_integration/foundation/](./kaly_dify_integration/foundation/README.md) — Dify Integration Layer 1 (Foundation): product layer unchanged, existing products migrate seamlessly to the Kaly runtime
> 4. **Module 4**: [kaly_dify_integration/evolution/](./kaly_dify_integration/evolution/README.md) — Dify Integration Layer 2 (Evolution): product-layer evolution and open ecosystem for native Kaly capabilities
> 5. **Upstream Primitive Layer**: [opensol/README.md](./opensol/README.md) — `packages/opensol` 3-layer architecture, honest capability contract, planned extensions (**O1–O6**), and explicit non-goals

---

## 1. Evolution Goals and Standalone Product Boundaries

**Kaly** (API v3) is built by default on `pydantic-ai` (2.78+), evolving from legacy single-process stateless single-Run executors into:

> **A Standalone Headless Persistent Agent Runtime**: decoupled Gateway and Loop Worker processes, dedicated PostgreSQL persistent runtime state, faithful complete agent trajectory recording with pragmatic best-effort Checkpoint rebuild, fully non-blocking async wait and wake, standalone **`Switchboard v1`** (`source_id`-isolated `Priority × Timeline` Inbox & Reply exchange decoupling `Thread` completely from `Channel`), pure homogeneous multi-party `Channel`s under a single `namespace` isolation boundary, flat `ResourceGroup` + physically transparent purely logical `Machine` M:N mounting, and a long-running Agent runtime pluggable across multiple Harnesses.

The `kaly/` kernel **strips out all Dify product concepts** (no `CallerScope` / `Conversation` / `Chatflow` / `BuildDraft` / `App` / static credentials) and decouples from its host via **5 pluggable outbound SPIs** (`AdmissionProvider` / `ModelGateway` / `ArtifactStore` / `ActorCallbackSink` / `TelemetrySink`; see [kaly/05-interfaces.md](./kaly/05-interfaces.md) §3). It can run standalone with `StandaloneAdapter`, or be consumed by Dify as its flagship host control plane through the built-in `DifyHostAdapter`.

### 1.1 Current Repository (v2) Baseline and Gaps

| Dimension | Current Baseline | Key Gaps (to Solve in Kaly) |
| --- | --- | --- |
| **Process & State** | `dify-agent` has no SQL DB and stores short-lived Run state only in non-Cluster Redis (`dify-agent/src/dify_agent/storage/redis_run_store.py`); scheduling runs on in-process `asyncio.Task`s (`dify-agent/src/dify_agent/runtime/run_scheduler.py`) co-located with the HTTP/SSE gateway | No cross-process takeover, no crash recovery, no `steer`; gateway deploys directly interrupt active Runs, and heavy tasks degrade long-lived connections |
| **Persistent Ledger & Resources** | Product and runtime ledgers live entirely in `api` DB (`api/models/agent.py`); v2 established mature `WorkspaceOwnerScope` host mappings (Workflow / Chatflow / Conversation / BuildDraft / Eval) | v2 `AgentWorkspace` + `AgentWorkspaceBinding` assumes a physical `/workspace` directory can be detached and shared across VMs, whereas E2B / OpenShell / Enterprise are self-contained containers/VMs; resources must be upgraded to purely logical `Machine`s with M:N `Thread` mounting and direct control APIs |
| **Reusable Capabilities** | `event_coalescer.py` (100ms / 4096 chars); `TieredCompaction` (`ClearToolResults` + `SummarizingCompaction`); `close_tool_admission()`; `agent-stub` reverse H2-over-WS tunnel with per-command isolated `tunnel_id`/`job_id`; `pydantic-ai-slim==2.78.0` and `pydantic-ai-harness>=0.78.0` | Needs evolution from single-Run abstraction to long-lived persistent `Thread`s, a Harness-independent standalone `EgressGate`, and physically transparent logical `Machine`s |
| **Workflow & Auth** | `graphon` already introduces `ExternalWait`; BYOA `ExternalAgentNode` and Human Input v2 implement `PauseRequestedEvent -> WorkflowPause -> enqueue_resume`; `AgentDifyctlPatService` supports zero-zero scope PATs; `docker-compose.yaml` already includes a dedicated `api_websocket` (`GeventWebSocketWorker`) | `DifyAgentNode` still blocks synchronously; `WorkflowTool` hardcodes pausing off; `/openapi/v1` lacks `AppMode.AGENT` endpoints and PAT Policy; `pat_resource_type` lacks `'agent'`; `api_websocket` is currently gated under the `collaboration` profile |

---

## 2. End-to-End Global Architecture (Standalone Kaly Product (API v3) x Dify Host Integration)

```mermaid
flowchart TB
    subgraph ClientSide["Clients and Public Ingress"]
        Client["Browser / External Client<br/>Console Cookie · WebApp Passport · Bearer"]
        Nginx["Nginx<br/>HTTP + WS Upgrade"]
        Client --> Nginx
    end

    subgraph DifyHost["Domain 2: Dify Host Integration (kaly_dify_integration: api/ · api_websocket · web/)"]
        API["Dify API (HTTP / OpenAPI / Workflow / Celery)<br/>DifyHostAdapter · Agent + Required PAT · CallerScope Isolation<br/>Product Host -> ResourceGroup Mapping · agent_v3_sessions Thin Index<br/>Layer 1 Compat Bridge -> Layer 2 ExternalWait / Async Workbench / Multi-Agent Room"]
        APIWS["api_websocket (GeventWebSocketWorker Edge Pool)<br/>Native Auth · Live RBAC per subscribe · 4003 Revocation Disconnect"]
        APIDB[("Dify api PostgreSQL")]
        API <--> APIDB
        APIWS --> APIDB
        API -. "Revocation broadcast (Redis)" .-> APIWS
    end

    subgraph KalyProduct["Domain 1: Kaly Standalone Product (kaly/ · API v3 · 100% Host-Agnostic)"]
        GW["kaly-gateway (MODE=gateway · Stateless · N Replicas)<br/>Control (/v3/*) & Member (/v3/member/*) HTTP APIs · Direct Machine Ingress<br/>WS /v3/stream & Full-Duplex WS /v3/member/stream (DB Replay + Redis Dedup Fan-Out)"]
        PG[("Kaly PostgreSQL<br/>Dedicated DB/Schema · Authoritative Runtime State (18 Tables)<br/>ResourceGroups · Machines · Snapshots · ThreadMachines (M:N)<br/>Channels · ChannelMembers (M:N) · Messages · MemberCallbacks<br/>SwitchboardEndpoints · SwitchboardSources · SwitchboardInbox · Threads · Events · Checkpoints")]
        REDIS[("Kaly Redis<br/>Real-Time Delta Pub/Sub · Wake/Callback-Wake/Steer/Cancel/Membership Nudges")]
        WK["kaly-worker (MODE=worker · Execution Pool · M Replicas)<br/>SKIP LOCKED + Lease/Fencing · Thread Loop / OAR Driver · Switchboard v1 · MemberCallbackWorker<br/>SwitchboardEgressGate · ChannelSwitchboardAdapter · Reverse-H2 Transport & MCP Proxy · Reaper & GC · 5 Outbound SPIs"]
        MCH["Machine Runtime (Generic OpenSolMachineRuntime)<br/>Capability-Driven Managed & Attached OpenSOL Backends / Custom"]

        GW <--> PG
        GW <--> REDIS
        WK <--> PG
        WK <--> REDIS
        WK <--> MCH
    end

    Nginx -- "HTTP / OpenAPI" --> API
    Nginx -- "Client WebSocket" --> APIWS
    API -- "Inbound HTTP Control API<br/>(Bearer API Token)" --> GW
    APIWS -- "Multiplexed Internal WS /v3/stream<br/>(Bearer API Token)" --> GW
    WK -- "5 Pluggable Outbound SPIs<br/>(DifyHostAdapter -> Inner API + /openapi/v1/*;<br/>or StandaloneAdapter -> Models/S3/Webhook)" --> API
```

---

## 3. Module Responsibility Boundary Matrix

Strictly follows repository architecture rules `DIFY-EXT-01/02` (strongly typed boundaries, single write ownership) and `DIFY-SEC-01/03/04/05/10` (centralized live authorization, non-cacheable decisions, immediate revocation, zero static credentials, no long-lived tokens in query strings):

| Responsibility Area | Domain 1: Kaly Standalone Product (`kaly/`, API v3) Owns | Domain 2: Dify Host Integration (`kaly_dify_integration/`) Owns |
| --- | --- | --- |
| **Core Concept Boundaries** | 6 host-agnostic runtime primitives: `ResourceGroup` / `Machine` / `Channel` / `Switchboard` (`Switchboard v1`) / `Thread` / `Checkpoint` (see [kaly/concepts.md](./kaly/concepts.md)) | Host identity & product folding: `Agent` + `api/`-internal `CallerScope` (Layer 1), and externally folded `Agent` / `Channel` / `Participant` / `Machine` product model (Layer 2) |
| **Runtime State & Conversation Source of Truth** | Dedicated PostgreSQL DB/Schema + Alembic migrations (18 tables): all runtime state, messages, faithful trajectory events, Checkpoints, `ToolEffect`, `Snapshot`, `ResourceGroup` / `Machine` / M:N mounts, `Switchboard` endpoints/sources/inbox (`Switchboard v1`), `Channel` / `ChannelMember` (M:N), `MemberCallback` / `MemberCallbackDelivery`, and background GC | **Zero double-writing of message bodies to `api.messages`**; maintains only product catalogs, host-to-`ResourceGroup` ownership mappings (`agent_v3_sessions` thin index table), and incremental billing/monitoring aggregates |
| **Execution, Orchestration & Machine** | Gateway/Worker split, single-writer leases, persistent Agent Loop & OAR Machine-hosted driver, standalone `Switchboard v1` (`source_id`-isolated `Priority × Timeline` Inbox & `SwitchboardEgressGate`), pure homogeneous `Channel` bus plugging into `Switchboard v1` via `channel_switchboard`, optional credit-bucket anti-loop, purely logical `Machine` (physically transparent online state + backend TTL fallback), standalone Reverse-H2 Transport + Streamable HTTP MCP-over-Tunnel, and 5 outbound SPIs | `DifyHostAdapter`, product host lifecycle decisions (`retire`/`tombstones`), Layer 1 compatibility bridges (SSE & sync `DifyAgentNode`) -> Layer 2 Graphon `ExternalWait` + async `spawn_workflow`/`resume_workflow` + `actor-callbacks` |
| **Identity, RBAC & Credentials** | Zero persisted static credentials; **unaware of `CallerScope`, `user_from/user_id`, and `app_id`**; consumes short-lived in-memory credentials supplied by the `AdmissionProvider` SPI; aborts affected runtime state upon `POST /v3/revocations` | `Agent` existence identity and `api/`-internal `CallerScope` isolation, required bound PAT (`AgentDifyctlPatService`), `wake-admission` live authorization, `/openapi/v1` `AppMode.AGENT` and `PAT` Policy extensions |
| **Real-Time Streaming & Public Ingress** | Multiplexed `WS /v3/stream`: sole implementation of `DB after_seq -> replay_end -> Redis live` dedup state machine, loop-side coalescing/debouncing, and `include_execution_steps` trajectory piggybacking | `api_websocket` terminates public WS (natively reusing full Dify auth and real-time RBAC, maintaining a small pool of multiplexed internal connections, role-locking `include_execution_steps` and channel-level visibility, disconnecting with `4003` on revocation); Nginx & Docker Compose orchestration |

---

## 4. Complete Navigation Across the Four Modules

### Global Risk & Decision Ledger

| Document | Contents |
| --- | --- |
| [decisions.md](./decisions.md) | Register of 8 key architectural risks (**R1–R8**) and ledger of 13 locked decisions (**LD-1 ~ LD-13**), tagged with Module 1–4 ownership and authoritative section links |

### Domain 1: Kaly Standalone Product (`kaly/`, API v3, 100% Host-Agnostic)

| Module | Document | Core Contents |
| --- | --- | --- |
| **Overview** | [kaly/README.md](./kaly/README.md) | Standalone Headless Persistent Agent Runtime positioning, three OAR foundational contracts, and internal architecture overview |
| **Module 1: Core Concepts** | [kaly/concepts.md](./kaly/concepts.md) | **Six core runtime primitives (`ResourceGroup` / `Machine` / `Channel` / `Switchboard` (`Switchboard v1`) / `Thread` / `Checkpoint`)**: ownership boundaries vs. reference/switchboard edges, three lifetime tiers & three-stage lifecycle, and five core runtime invariants |
| **Module 2: Kernel & Contracts** | [kaly/01-runtime-and-storage.md](./kaly/01-runtime-and-storage.md) | Process split (`MODE=gateway\|worker\|all`), PG `SKIP LOCKED` + `Lease/Fencing Token`, `MemberCallbackWorker`, Redis lightweight nudges, Lease Reaper, 18 core PostgreSQL tables (including `kaly_switchboard_*`), and three-stage background GC |
| **Module 2: Kernel & Contracts** | [kaly/02-agent-loop.md](./kaly/02-agent-loop.md) | `Thread` vs. `Checkpoint` separation, 4-state machine, `Switchboard v1` `Priority × Timeline` consumption & continuation loop, two-phase `ToolEffect` ledger, faithful `kaly_thread_events` agent trajectory ledger & pragmatic best-effort `Checkpoint` rebuild, non-blocking waits + binary `allow \| deny` tool policies, dual-mode Cancel/Steer, and Compaction |
| **Module 2: Kernel & Contracts** | [kaly/03-egress-and-messaging.md](./kaly/03-egress-and-messaging.md) | **`Switchboard v1`** (`SwitchboardEgressGate` `@to: <source_id>`/`DONE` + `reply` + `deliver_draft` + `SwitchboardReplySink`), `Channel <-> Switchboard v1` external adapter (`channel_switchboard`), faithful per-thread trajectory stream vs. pure homogeneous `Channel` bus, Write-Ahead Log + Live Fan-Out, structured `to` + `reply_to` + `woken_members` GIN filtering, zero-delay signed webhooks, and optional credit-bucket anti-loop |
| **Module 2: Kernel & Contracts** | [kaly/04-machine-and-stub.md](./kaly/04-machine-and-stub.md) | Flat `ResourceGroup` + logical `Machine` (`ownership_mode: managed \| attached`, 4 honest states, unified `sleep_behavior` & Layer-1 `keep_awake`, unified `Fork` + pure logical `Snapshot` with `ForkFidelity`), M:N mounting with frozen LLM tools & `<machine_state_update>` Prompt deltas, layered `ArtifactStore` × OpenSOL `Connection.transfer` × daemon file transfer, and zero-static-credential memory model |
| **Module 2: Kernel & Contracts** | [kaly/05-interfaces.md](./kaly/05-interfaces.md) | Standalone product boundary contract: 6 inbound HTTP Control API groups (including `Switchboard v1`) + multiplexed `WS /v3/stream` + 5 pluggable outbound SPIs (`StandaloneAdapter` vs. host adapters) + `Channel`-free Agent Runtime Tools (§4) + Channel Member Plane (`/v3/member/*`, full-duplex `WS /v3/member/stream`, zero-delay webhooks, and `packages/kaly_member`, §5) |
| **Module 2: Kernel & Contracts** | [kaly/06-transport-mcp-and-oar.md](./kaly/06-transport-mcp-and-oar.md) | Standalone Machine Reverse-H2 Transport (`TransportTunnel`, `/v1/capabilities`, `/v1/state`, `/v1/reset-ephemeral`, excluding `/v1/exec`, `/v1/processes/*`, Landlock, daemon job queues, terminal multiplexers, and host business routes), Streamable HTTP MCP-over-Tunnel (`/mcp/runtime` & `/mcp/ext/*`), and OAR Machine-hosted execution (`machine_local` Checkpoint soft affinity `host_machine_id`) |
| **Module 2: Shared Integrations** | [kaly/07-machine-opensol-and-transport.md](./kaly/07-machine-opensol-and-transport.md) | Host-agnostic implementations shared by both Kapy and Dify: generic zero-hardcoding `OpenSolMachineRuntime` (`packages/opensol`) and modular Go `packages/kaly-machine` library / OAR wiring (`packages/mcp_gateway` deferred) |
| **Module 2: Shared SPIs** | [kaly/08-standalone-adapter-and-shared-plumbing.md](./kaly/08-standalone-adapter-and-shared-plumbing.md) | Shared SPI runtime plumbing used by all hosts + built-in reference `StandaloneAdapter` (5 default SPI implementations) |

### Domain 1B: OpenSOL Infrastructure Primitive Layer (`opensol/` -> `packages/opensol/`)

| Module | Document | Core Contents |
| --- | --- | --- |
| **OpenSOL Design & Evolution** | [opensol/README.md](./opensol/README.md) | Strictly 3-layer Rust + PyO3 primitive layer (`SandboxManager` / `Connection` / `ProcessManager`), honest capability contract, planned upstream extensions (**O1–O6**: `set_timeout`, `expose_port`, `list_backends`/`inspect_capabilities`, `max_output_bytes` + `Connection.transfer`, `SandboxInfo` timeouts, structured `ForkCapabilities`), and explicit non-goals (no Landlock in `LocalConfig`, no Layer-4 POSIX FileSystem) |

### Domain 2: Dify Host Integration (`kaly_dify_integration/`, Two-Layer Evolution)

| Module | Document | Core Contents |
| --- | --- | --- |
| **Overview** | [kaly_dify_integration/README.md](./kaly_dify_integration/README.md) | Two-layer evolution charter, Layer 1 vs. Layer 2 capability split table, and overall delivery roadmap |
| **Module 3: Layer 1 (Foundation)**<br/>*Product unchanged; existing products run on Kaly runtime* | [kaly_dify_integration/foundation/README.md](./kaly_dify_integration/foundation/README.md) | Layer 1 zero-breaking-change principles and rollout scope |
| **Module 3: Layer 1 (Foundation)** | [kaly_dify_integration/foundation/01-host-adapter-and-auth.md](./kaly_dify_integration/foundation/01-host-adapter-and-auth.md) | `DifyHostAdapter` (implementing all 5 SPIs), `Agent` existence identity and `api/`-internal `CallerScope` isolation, required bound PAT & Workspace RBAC, `wake-admission` and dual-path real-time revocation, published config version pointers, and `env_generation` |
| **Module 3: Layer 1 (Foundation)** | [kaly_dify_integration/foundation/02-existing-products-and-storage.md](./kaly_dify_integration/foundation/02-existing-products-and-storage.md) | Zero `api.messages` double-writes, existing product host -> `ResourceGroup` ownership matrix, thin compatibility bridges for legacy SSE `/chat-messages` and sync `DifyAgentNode`, `agent_v3_sessions` thin index table, Console logs/search/export/Sandbox panel, and `retire`/`tombstones` closure |
| **Module 3: Layer 1 (Foundation)** | [kaly_dify_integration/foundation/03-ws-edge-and-deployment.md](./kaly_dify_integration/foundation/03-ws-edge-and-deployment.md) | `api_websocket` native-auth edge ingress layer (Option B2), `4003` revocation disconnect and backpressure isolation, `docker-compose.yaml` orchestration, and Nginx WS Upgrade config |
| **Module 4: Layer 2 (Evolution)**<br/>*Iterate Dify products for native Kaly capabilities* | [kaly_dify_integration/evolution/README.md](./kaly_dify_integration/evolution/README.md) | Layer 2 evolution goals, prerequisites, and Phase 2A/2B/2C delivery cadence |
| **Module 4: Layer 2 (Evolution)** | [kaly_dify_integration/evolution/01-product-concepts-and-workbench.md](./kaly_dify_integration/evolution/01-product-concepts-and-workbench.md) | Product-layer external concept folding (`Agent` / `Channel` / `Participant` / `Machine` + single unified WS `include_execution_steps`), real-time async collaboration workbench (`steer` / withdraw / dual-mode `cancel` / `compact` / `rebuild` / `fork`), zero-migration 1:1-to-Multi-Agent `ROOM` promotion, and evolution comparison across 6 entry points |
| **Module 4: Layer 2 (Evolution)** | [kaly_dify_integration/evolution/02-workflow-bidirectional-actors.md](./kaly_dify_integration/evolution/02-workflow-bidirectional-actors.md) | Unified `ExecutionActor` 5 primitives, deadlock-free bidirectional Agent <-> Workflow suspension loop, `DifyAgentNode` integration with Graphon `ExternalWait` and 4 host boundaries, async Workflow triggers replacing sync `WorkflowTool`, `actor-callbacks -> enqueue_resume`, cross-App trust boundaries, and `credit_pool_group_id` propagation |
| **Module 4: Layer 2 (Evolution)** | [kaly_dify_integration/evolution/03-openapi-and-persistent-machines.md](./kaly_dify_integration/evolution/03-openapi-and-persistent-machines.md) | `/openapi/v1` `AppMode.AGENT` and v3 routes, `PersonalAccessTokenPolicy`, `pat_resource_type` support for `'agent'`; direct managed `Machine` product experience; future `owner_type = CALLER_SCOPE` cross-session persistent personal `Machine`s and unified `Agent` Memory boundaries |
| **Moved from Kaly** | [kaly_dify_integration/moved_from_kaly/README.md](./kaly_dify_integration/moved_from_kaly/README.md) | Host-specific designs moved out of Kaly into Dify ownership: [actor-links.md](./kaly_dify_integration/moved_from_kaly/actor-links.md), [enterprise-backend-and-v2-migration.md](./kaly_dify_integration/moved_from_kaly/enterprise-backend-and-v2-migration.md), [release-env-generation.md](./kaly_dify_integration/moved_from_kaly/release-env-generation.md), and [config-version-policy-and-agent-identity.md](./kaly_dify_integration/moved_from_kaly/config-version-policy-and-agent-identity.md) |

### Domain 3: Kapy SPI Integration Package (`kaly_kapy_integration/` -> `packages/kapy_integration/`)

| Module | Document | Core Contents |
| --- | --- | --- |
| **Kapy Integration Package** | [kaly_kapy_integration/README.md](./kaly_kapy_integration/README.md) | Independent Python package (`packages/kapy_integration`, `uv` + `pyrefly`) loaded by `apps/kaly/server` at startup (`KALY_INTEGRATION=kapy`), implementing the 5 `kaly.spi` `Protocol`s against Kapy without DB sharing or circular imports |

### Domain 4: Kapy Full-Stack Product App (`kapy/` -> `apps/kapy/`) & Deferred Memos (`memos/`)

| Module | Document | Core Contents |
| --- | --- | --- |
| **Kapy App Overview** | [kapy/README.md](./kapy/README.md) | Minimal full-stack product (`apps/kapy/backend` FastAPI + `apps/kapy/frontend` Vue 3) exposing Kaly core capabilities while connecting to `apps/kaly/server` strictly as an external HTTP/WS service |
| **Kapy Backend & Storage** | [kapy/01-backend-and-storage.md](./kapy/01-backend-and-storage.md) | FastAPI backend (`uv` + `pyrefly`), external Kaly HTTP/WS client & stream relay, minimal independent SQLModel/Alembic DB (providers/machine profiles/agents, zero Kaly message duplication), and `/internal/kaly/*` endpoints for `kapy_integration` |
| **Kapy Vue Frontend** | [kapy/02-vue-frontend.md](./kapy/02-vue-frontend.md) | Vue 3 + Vite + TypeScript SPA directly presenting Kaly's core primitives (Channels 1:1 & Multi-Agent, Threads, OpenSOL Machines, ResourceGroup lifecycle & credits, plus minimal Agent/Provider Settings) |
| **Deferred Package Memo** | [memos/mcp-gateway-persistent-sessions.md](./memos/mcp-gateway-persistent-sessions.md) | *(Out of current Kaly scope / deferred)* Engineering memo to extend `packages/mcp_gateway` from per-request (serverless) to opt-in resident/persistent upstream sessions (`downstream_session` / `gateway`) and embedded `grant_resolver` for future adoption |
