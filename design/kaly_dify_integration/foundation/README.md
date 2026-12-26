# Dify Integration Layer 1 (Foundation): Existing Products Running on Kaly

Back to Dify Integration Overview: [../README.md](../README.md) · Standalone Kaly Core: [../../kaly/README.md](../../kaly/README.md) · Global Decision Ledger: [../../decisions.md](../../decisions.md)

---

## 1. Layer 1 Goals and Core Principles

Layer 1 (`foundation/`) replaces Dify's legacy single-process v2 runtime with the standalone Kaly foundational Agent runtime without breaking existing Dify frontend pages or Service APIs:

1. **Zero regression in existing product surfaces**: Console Preview/Build, Sandbox file panel, WebApp/Explore chat, Service API `/v1/chat-messages`, Console logs/export/dashboards, Workflow/Chatflow `DifyAgentNode`, and Evaluation runs continue operating seamlessly;
2. **Clean storage ownership (LD-4 / LD-11)**: Dify `api/` retains authoritative ownership of Conversations, user-facing chat messages, `agent_v3_sessions`, and RBAC, while Kaly owns persistent `Thread` execution state, integrated `Switchboard` inbox, faithful `kaly_thread_events` trajectory, `control_plane` Checkpoints, durable `kaly_outbound_deliveries`, and Tier-1 OpenSOL `Machine`s;
3. **Production reliability foundation**: Gateway/Worker split (zero Redis RPC), PG `SKIP LOCKED` + `Lease/Fencing`, zero static credentials, real-time revocation, and Stage-2/3 `ResourceGroup` retirement.

---

## 2. Layer 1 Document Inventory

| Document | Core Contents | Related Decisions |
| --- | --- | --- |
| [01-host-adapter-and-auth.md](./01-host-adapter-and-auth.md) | `DifyHostAdapter` (5 optional Python SPI overrides), `Agent` identity & `CallerScope`, mandatory bound PAT & Workspace RBAC, `wake-admission`, dual-path revocation, and Dify-owned config versioning | **LD-6 / LD-8 / LD-9** |
| [02-existing-products-and-storage.md](./02-existing-products-and-storage.md) | Dify-owned conversation/message storage + `agent_v3_sessions`, host -> `ResourceGroup` ownership matrix, legacy SSE & `DifyAgentNode` bridges, and `retire`/`tombstones` closure | **LD-4 / LD-7 / LD-12** |
| [03-ws-edge-and-deployment.md](./03-ws-edge-and-deployment.md) | Edge auth tier relaying Kaly SSE (`GET /v3/threads/{id}/stream`), real-time revocation termination, and Docker Compose / Nginx orchestration | **LD-1 / LD-5 / LD-10** |
