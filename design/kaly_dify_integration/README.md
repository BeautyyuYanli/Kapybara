# Dify Host Integration Reference Architecture (`kaly_dify_integration`)

Back to Overview: [../README.md](../README.md) · Standalone Kaly Core: [../kaly/README.md](../kaly/README.md) · Kaly Core Concepts: [../kaly/concepts.md](../kaly/concepts.md) · Decision Ledger: [../decisions.md](../decisions.md)

---

## 1. Positioning and Two-Layer Evolution Split

Kaly (`apps/kaly/server`, API v3) is an **independent, host-agnostic foundational Agent execution service** exposing strictly 4 runtime primitives (`ResourceGroup`, `Machine` + `Snapshot`, `Thread` with integrated `Switchboard`, `Checkpoint`), standard HTTP `/v3/*`, SSE observation (`GET /v3/threads/{id}/stream`), and durable signed Outbox callbacks (`kaly_outbound_deliveries`).

Because Kaly intentionally excludes chat rooms/`Channel`s, user accounts, RBAC, and multi-agent anti-loop policies (**LD-11**), **Dify `api/` is the authoritative owner of all product-layer Conversations, Multi-Agent Rooms, Chat Messages, `@` routing, Multi-Agent anti-loop budgets, and Workflow/Subagent actor graphs**, while delegating persistent Agent execution and Tier-1 OpenSOL sandboxes to Kaly:

- **Layer 1 ([foundation/](./foundation/README.md)) — Product layer unchanged, existing products running on Kaly**:
  - `DifyHostAdapter` (custom Python SPI plugin overriding `AdmissionProvider`, `ModelGateway`, `ArtifactStore`, `ActorCallbackSink`, and `TelemetrySink` against Dify Inner APIs), `Agent` + bound PAT + `CallerScope`, `agent_v3_sessions` & Dify-owned conversation messages ingesting Kaly `reply_committed` Outbox callbacks, legacy SSE & `DifyAgentNode` bridges, and SSE edge ingress (`api_websocket` / Nginx) + `MODE=gateway|worker` deployment.
- **Layer 2 ([evolution/](./evolution/README.md)) — Product-layer evolution for native async Kaly capabilities**:
  - Real-time async collaboration workbench (`steer`, `withdraw`, dual-mode `cancel`, `compact`, `reset-context`), Dify-owned Multi-Agent `ROOM`s feeding Kaly `Thread`s via Switchboard `source_id = "room:<room_id>"`, deadlock-free bidirectional Agent <-> Workflow suspension (`ExternalWait` + `OutboundCallbackWorker` -> `enqueue_resume`), `/openapi/v1` `AppMode.AGENT` + PAT extensions, and direct managed `Machine` experiences.

---

## 2. Document Navigation

### Layer 1 (Foundation)

| Document | Core Contents |
| --- | --- |
| [foundation/README.md](./foundation/README.md) | Layer 1 goals and scope |
| [foundation/01-host-adapter-and-auth.md](./foundation/01-host-adapter-and-auth.md) | `DifyHostAdapter` (5 SPIs), `Agent` identity & `CallerScope` isolation, mandatory bound PAT & RBAC, `wake-admission`, dual-path revocation, and Dify-owned config versioning |
| [foundation/02-existing-products-and-storage.md](./foundation/02-existing-products-and-storage.md) | Dify-owned conversation/message storage + `agent_v3_sessions`, product host -> `ResourceGroup` ownership matrix, legacy SSE & `DifyAgentNode` bridges, and `retire`/`tombstones` closure |
| [foundation/03-ws-edge-and-deployment.md](./foundation/03-ws-edge-and-deployment.md) | Edge auth & Kaly SSE relay (`GET /v3/threads/{id}/stream`), real-time revocation termination, and Docker Compose / Nginx orchestration |

### Layer 2 (Evolution)

| Document | Core Contents |
| --- | --- |
| [evolution/README.md](./evolution/README.md) | Layer 2 objectives and rollout phases |
| [evolution/01-product-concepts-and-workbench.md](./evolution/01-product-concepts-and-workbench.md) | Product concept folding (`Agent` / Dify `Room` / `Participant` / `Machine`), real-time async workbench, and Dify-owned Multi-Agent `ROOM` routing & anti-loop |
| [evolution/02-workflow-bidirectional-actors.md](./evolution/02-workflow-bidirectional-actors.md) | Unified `ExecutionActor` 5 primitives, deadlock-free bidirectional Agent <-> Workflow suspension via Kaly Switchboard + `OutboundCallbackWorker`, and 4 Workflow/Chatflow host boundaries |
| [evolution/03-openapi-and-persistent-machines.md](./evolution/03-openapi-and-persistent-machines.md) | `/openapi/v1` `AppMode.AGENT` & PAT extensions, direct managed `Machine` UX, and future `CALLER_SCOPE` persistent `Machine`s + unified `Agent` Memory |

### Host-Owned Designs Moved Out of Kaly (`moved_from_kaly/`)

| Document | Core Contents |
| --- | --- |
| [moved_from_kaly/README.md](./moved_from_kaly/README.md) | Index of Dify-owned orchestration, backend, and release policies kept strictly outside Kaly core |
| [moved_from_kaly/actor-links.md](./moved_from_kaly/actor-links.md) | Dify-owned `agent_actor_links` parent-child actor graph & cascading cancel |
| [moved_from_kaly/config-version-policy-and-agent-identity.md](./moved_from_kaly/config-version-policy-and-agent-identity.md) | Dify-owned `config_version_policy`, first-class `agent_id`, and `Agent` -> `ResourceGroup` tombstone fan-out |
| [moved_from_kaly/enterprise-backend-and-v2-migration.md](./moved_from_kaly/enterprise-backend-and-v2-migration.md) | Dify proprietary `EnterpriseMachineBackend` plugin and legacy v2 cutover notes |
| [moved_from_kaly/release-env-generation.md](./moved_from_kaly/release-env-generation.md) | Dify-owned `env_generation` release rotation policy and dynamic `base_snapshot_id` staleness check |
