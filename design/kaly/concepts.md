# Kaly Core Concepts, Ownership, and Lifecycle (Concepts)

Back to Kaly Overview: [README.md](./README.md) · Global Overview: [../README.md](../README.md) · Global Decision Ledger: [../decisions.md](../decisions.md)

> **Document Scope**: Single authoritative conceptual definition for the standalone Kaly foundational Agent runtime (API v3). Kaly defines strictly **4 core runtime primitives (`ResourceGroup`, `Machine` + `Snapshot`, `Thread` with integrated `Switchboard`, and `Checkpoint`)** partitioned by a single isolation key (`namespace`, defaulting to `"default"`), with zero awareness of host users, chat rooms/`Channel`s, or multi-agent routing policies.

---

## 1. Overview of the Four Runtime Primitives and Host Boundary

```text
[External Host Control Plane (Kapy / Dify / Custom Orchestrator)]
  Owns: users & RBAC · multi-party Rooms/Conversations & chat history · @ routing & multi-agent anti-loop
        Agent catalogs & config snapshots · subagent/workflow graphs · credential vault
  Passes to Kaly only: namespace (default "default") + optional opaque profile_id + HTTP control commands
  Receives from Kaly: SSE observation stream (GET /v3/threads/{id}/stream) + durable signed Outbox webhooks

==================== Strongly Typed HTTP (/v3/*) + SSE + Built-In HTTP Admission & Signed Webhooks ====================

[Kaly Standalone Foundational Agent Runtime (No Users · No Channels · Zero Static Credentials · Dedicated PG DB)]
Namespace (sole isolation boundary; cross-namespace edges always fail closed with 403 cross_namespace_forbidden)
  └── ResourceGroup (pure flat lifecycle fate-sharing container; zero hierarchy, zero credit/anti-loop state)
        ├── 0..N  Machine      (purely logical Tier-1 OpenSOL execution space; single owner RG; M:N mounted by same-namespace Threads)
        │           └── Snapshot (pure logical immutable fork point, decoupled from source Machine lifetime)
        └── 0..N  Thread       (standalone persistent single-agent execution identity with integrated Switchboard mailbox)
                    ├── kaly_switchboard_sources (per-Thread source_id bindings: writable | read-only)
                    ├── kaly_switchboard_inbox   (per-Thread prioritized low | normal | high inbound queue)
                    ├── kaly_thread_events       (faithful, lossless monotonic trajectory & committed reply ledger)
                    ├── kaly_tool_effects        (two-phase tool side-effect ledger; binary allow | deny tool policy)
                    ├── kaly_outbound_deliveries (durable PG SKIP LOCKED outbox for committed reply & lifecycle webhooks)
                    └── Checkpoint               (disposable control_plane working-memory snapshot for pydantic-ai)
```

---

## 2. Authoritative Definitions of the Four Core Primitives

| Primitive | Ownership & Cardinality | Core States, Responsibilities, and Key Boundaries | Detailed Reference |
| --- | --- | --- | --- |
| **`ResourceGroup`** | Belongs to a `namespace` (defaults to `"default"`); **completely flat with zero parent-child hierarchy**; independently owns `0..N Machine` (+ `Snapshot`) and `0..N Thread` | Purely logical **lifecycle fate-sharing reclamation container** (`status: active \| retired`). Bundles resources belonging to the same host lifecycle unit for synchronized retirement. Contains **zero multi-agent anti-loop credits or pause switches** and **is not an isolation boundary** (`namespace` is the sole cross-entity isolation boundary; cross-namespace edges fail closed with `403 cross_namespace_forbidden`). | [01-runtime-and-storage.md](./01-runtime-and-storage.md) §3–4 |
| **`Machine`** *(+ logical `Snapshot`)* | Strictly owned by a **single owner `ResourceGroup`**; **`M:N` mounted** with any same-`namespace` `Thread` (`kaly_thread_machines`) | Purely logical execution and tool space backed by Tier-1 `packages/opensol` with immutable **`ownership_mode: managed \| attached`** (aligned 1:1 with OpenSOL `BackendCapabilities.sandboxes`) and 4 honest states (**`active \| retired \| destroyed \| detached`**): `managed` instances reclaim via `active -> retired -> destroyed` and surface unilateral loss as `MachineLostError`; `attached` instances bind external hosts and unbind synchronously via `active -> detached` without touching external hosts (`MachineUnavailableError` on reachability failure). Physical online/sleep state is transparent (`sleep_behavior: never \| ephemeral \| hibernate_on_idle` + Layer-1 bounded `keep_awake` + Generalized Worker Idle Stopper; no `pause/resume`). Supports unified live **`Fork`** (`Machine -> Machine`, `parent_machine_id`) and pure logical immutable **`Snapshot`** (`Machine -> Snapshot -> 0..N Machine`, `base_snapshot_id`) with honest fail-closed **`ForkFidelity`** (`memory_and_fs \| filesystem_only \| none`), frozen per-session LLM `tools` + `<machine_state_update>` Prompt deltas, and 2-layer file transfer (`ArtifactStore` × OpenSOL `Connection.transfer`). | [04-machine-and-sandbox.md](./04-machine-and-sandbox.md), [06-opensol-machine-runtime.md](./06-opensol-machine-runtime.md) |
| **`Thread`** *(with integrated `Switchboard`)* | Independently owned by a single `ResourceGroup` (`1 : 0..N`); **`M:N` mounted** with `Machine`s; carries optional opaque `profile_id` | **Standalone persistent single-agent execution identity & duplex mailbox** (4 states: `idle \| running \| interrupted \| archived`). Owns the single-writer `Lease + fencing_token`, `last_config_hash`, M:N `kaly_thread_machines` mounts, two-phase `kaly_tool_effects`, **`Switchboard` (`kaly_switchboard_sources` + `kaly_switchboard_inbox`)**, **`kaly_thread_events`** (faithful monotonic execution trajectory & committed reply ledger), and durable **`kaly_outbound_deliveries`** outbox. `Switchboard` isolates inbound traffic by `source_id` (`priority: low \| normal \| high`, same-source FIFO, `withdraw`, `idempotency_key`) and commits complete `reply_committed` records outbound (`reply(source_id, content, attachments?)` or sole-writable-source final text), while read-only token deltas stream strictly on the `Thread`'s SSE observation feed. `Thread` has zero awareness of host chat rooms/`Channel`s or peer `Thread`s. | [02-agent-loop.md](./02-agent-loop.md), [03-switchboard-and-streaming.md](./03-switchboard-and-streaming.md) |
| **`Checkpoint`** | Strictly subordinate to a single `Thread` (`control_plane` only) | **Disposable physical working-memory snapshot** (`kaly_thread_checkpoints` in PostgreSQL for Worker-hosted `pydantic-ai`). Persisted synchronously alongside `kaly_tool_effects` within a turn to guarantee crash recovery and avoid non-idempotent tool replay; supports cross-provider history sanitization (**LD-9**) and `TieredCompaction`. Across turns or after cold GC / `POST /v3/threads/{id}/reset-context`, it is disposable and re-initialized cleanly via lightweight conversation summary from `kaly_thread_events` without attempting cross-harness or provider-opaque trajectory projection. | [02-agent-loop.md](./02-agent-loop.md) §1.1, §2.3 |

---

## 3. Ownership Boundaries vs. Detachable Mount Edges

Kaly strictly separates **single-owner fate-sharing ownership** from **detachable same-`namespace` reference edges**:

| Mechanism / Table | Nature | Cross-`ResourceGroup` Allowed? | Behavior on `retire` / `archive` |
| --- | --- | --- | --- |
| `kaly_machines.resource_group_id`<br/>`kaly_snapshots.resource_group_id`<br/>`kaly_threads.resource_group_id` | **Single-owner ownership** | No (strictly one owner `ResourceGroup`) | Retiring the owner `ResourceGroup` synchronously archives owned `Thread`s (force-stopping running turns and dropping unconsumed inbox items), marks owned `managed` `Machine`s `retired` (destroyed asynchronously by GC), and synchronously detaches owned `attached` `Machine`s without touching external hosts. |
| `kaly_switchboard_sources` & `kaly_switchboard_inbox` | **Subordinate to 1 `Thread`** (`ON DELETE CASCADE`) | N/A (owned by `thread_id`) | Unbinding a `source_id` immediately revokes outbound `reply(source_id, ...)` write permission for that line without archiving the `Thread` or affecting sibling sources. Archiving the `Thread` drops pending inbox items and blocks new writes. |
| `kaly_thread_machines` | **M:N `Machine` mount edge** | **Yes, anywhere within the same `namespace`** (`403 cross_namespace_forbidden` across namespaces) | Retiring a borrowing `ResourceGroup` or archiving a borrowing `Thread` **only unmounts the edge and never destroys or detaches the external `Machine`**. Retiring the owning `ResourceGroup` or the individual `Machine` destroys (`managed`) or detaches (`attached`) it and force-detaches all mounts pointing to it. |

---

## 4. Three-Stage Lifecycle

1. **Stage 1 — Turn Idle (`idle`)**: After completing a turn (or waiting on an external actor/HITL response), the `Thread` releases its single-writer lease at zero compute cost. Mounted `Machine`s release their turn-scoped in-memory `MachineLease` (stopping local keepalive while logical status stays `active`; physical sleep follows backend TTL or the Idle Stopper).
2. **Stage 2 — Business Retirement (`retire` / local `archive`)**:
   - **`POST /v3/resource-groups/{id}/retire`**: Synchronously transitions the group to `retired`, force-cancels and archives all owned `Thread`s (retaining read-only `kaly_thread_events` and emitting terminal callbacks), marks owned `managed` `Machine`s `retired -> destroyed` via GC, synchronously detaches owned `attached` `Machine`s, and unmounts any cross-group borrowed `Machine`s without harming external owners.
   - **Local orthogonal lifecycles**: `POST /v3/threads/{id}/archive` archives only that `Thread` and detaches its mounts (optional `retire_exclusive_machines`); `POST /v3/machines/{id}/retire` retires/detaches only that `Machine` and force-detaches mounts pointing to it without archiving any `Thread`.
3. **Stage 3 — Physical Purge (`POST /v3/tombstones` / Retention)**:
   - Writes deletion fences along native dimensions (`namespace | resource_group`) to prevent delayed callbacks from resurrecting deleted state, force-destroys any remaining `managed` `Machine`s, purges `ArtifactStore` blobs via `purge_scope`, and physically deletes all owned PostgreSQL rows (`kaly_threads`, `kaly_switchboard_*`, `kaly_thread_events`, `kaly_thread_checkpoints`, `kaly_tool_effects`, `kaly_outbound_deliveries`, `kaly_machines`, `kaly_snapshots`, `kaly_control_signals`).

---

## 5. Five Core Runtime Invariants

1. **Strict separation of faithful audit trajectory (`kaly_thread_events`) vs. disposable working memory (`kaly_thread_checkpoints`)**: Every inbound batch, context injection, model step (`thinking`/`text`/`tool_calls`/`usage`), full `tool_call`/`tool_result`, committed reply, and lifecycle fact is persisted monotonically in `kaly_thread_events`; `Checkpoint` is strictly a disposable `control_plane` `pydantic-ai` cache.
2. **Decoupled Switchboard committed replies vs. Thread-level read-only observation deltas (Scheme-2 Streaming)**: Switchboard delivers only complete `reply_committed` records (backed by durable `kaly_outbound_deliveries` outbox + `kaly_thread_events`); live token deltas (`thinking | text`) flow strictly on the `Thread`'s read-only SSE observation stream per `(turn_id, step)` with zero stream-level routing or retraction.
3. **Zero chat-room or multi-agent orchestration leakage into Kaly**: Kaly defines no `Channel`, no Member Plane, no internal `Thread -> Thread` delivery, and no multi-agent anti-loop credit buckets. Hosts own Rooms, chat history, routing, subagent graphs, and anti-loop policies.
4. **Physical `Machine` transparency and capability honesty**: Upper layers never call `pause/resume` or query live power state; all OpenSOL capabilities (including `ForkFidelity`, `sleep_behavior`, `keep_awake`, and `Connection.transfer`) are projected honestly with fail-closed validation.
5. **Host agnosticism, binary tool policy, and zero static credentials**: Kaly databases and Redis never store plaintext credentials or host user entities; runtime credentials live strictly in Worker memory via `AdmissionProvider`, and tool policies are purely binary (`allow | deny`).
