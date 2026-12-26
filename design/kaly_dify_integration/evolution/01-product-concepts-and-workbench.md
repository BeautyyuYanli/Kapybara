# Layer 2 (01): External Product Concepts, Real-Time Async Workbench, and Dify-Owned Multi-Agent Rooms

Back to Overview: [../../README.md](../../README.md) · Layer 2 Overview: [./README.md](./README.md) · Layer 1 Storage Mapping: [../foundation/02-existing-products-and-storage.md](../foundation/02-existing-products-and-storage.md) · Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-1 / LD-2 / LD-3 / LD-10 / LD-11**)

---

## 1. Product-Layer Concept Mapping (Dify `api/` Owns Rooms & Messages)

Kaly exposes 4 foundational execution primitives (`ResourceGroup`, `Machine` + `Snapshot`, `Thread` with integrated `Switchboard`, `Checkpoint`). Dify `api/` folds them with its own product entities into 4 intuitive product objects:

| External Product Concept | Owner & Mapping | Product Mental Model |
| --- | --- | --- |
| **`Agent`** | Dify `api/` (`Agent`, bound PAT, `AgentConfigSnapshot`, future Memory) | Digital coworker with identity, permissions, and long-term memory |
| **`Room` / `Conversation`** | Dify `api/` (owns room metadata, members, chat message table, `@` routing, and anti-loop guardrails; maps 1:1 to a Kaly `ResourceGroup`) | Shared 1:1 or multi-Agent collaboration space with lossless chat history |
| **`Participant`** | Maps to a Kaly `Thread` bound to `source_id = "room:<room_id>"` | Hidden by default in 1:1 chats; surfaced in multi-Agent rooms for member controls, execution traces, `cancel`, `compact`, and `reset-context` |
| **`Machine`** | Kaly logical `Machine` (`managed \| attached`, M:N mounted within `namespace`) | Managed cloud computer operable independently of chat |

`CallerScope`, `ResourceGroup`, and `Checkpoint` remain hidden backend details.

---

## 2. Real-Time Async Collaboration Workbench

Product interactions converge on **fast idempotent HTTP writes + SSE observation streams**:
- **Send / `steer`**: Posting a message to Dify persists it to Dify's room message table, resolves target `Participant`s (`Thread`s), and calls Kaly `POST /v3/threads/{id}/inbox(source_id="room:<room_id>", priority="normal" | "high")`.
- **Withdraw / Cancel / Context actions**: Map directly to Kaly `POST /v3/threads/{id}/withdraw`, `.../cancel(mode="cooperative" | "force")`, `.../compact`, and `.../reset-context`.
- **Two-stage Room termination**: `retire` calls Kaly `POST /v3/resource-groups/{rg_id}/retire` (destroying billable `Machine`s while keeping Dify room messages and Kaly `kaly_thread_events` read-only); `DELETE` calls Kaly `POST /v3/tombstones` for physical purge.
- **Role-tiered SSE observation**: Dify's edge relays Kaly's `GET /v3/threads/{id}/stream?after_seq=...&include_deltas=...` — granting Console/Developers full `assistant_step`/`tool_call`/`tool_result`/`thinking` visibility while restricting EndUsers to user-facing room messages and safe reply deltas.

---

## 3. Dify-Owned Multi-Agent Rooms & Anti-Loop Governance (LD-11)

Because Kaly excludes `Channel`s and multi-agent anti-loop budgets, Dify `api/` owns the entire multi-Agent room loop cleanly:
1. **Isomorphic 1:1 -> Multi-Agent promotion**: Adding a second `Agent` to an existing Conversation creates a Kaly `Thread` in the room's `ResourceGroup`, binds `source_id = "room:<room_id>"`, and records membership in Dify `api` DB with zero message migration.
2. **Callback ingestion & follow-up routing**: When Kaly's `OutboundCallbackWorker` delivers `reply_committed(source_id="room:<room_id>")` to `POST /inner/api/agent/v3/callbacks`, Dify idempotently persists the reply by `event_id` into Dify's room message table and evaluates Dify's room routing policy (`targeted | moderator | broadcast`, structured `@AgentName` -> `thread_id` resolution, no self-echo).
3. **Host-side anti-loop guardrails**: Dify enforces `hop_count < max_wake_hops`, optional per-room/group auto-wake credit budgets (`credit_pool_group_id`), and an immediate room-level `auto_wake_paused` emergency kill switch entirely inside `api/` before deciding whether to enqueue follow-up `POST /v3/threads/{next_id}/inbox` deliveries.
