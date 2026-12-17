# Moved from VoltAgent: Release `env_generation` & `snapshot_outdated` Policy

Back to Moved-from-VoltAgent Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Dify Host Adapter & Versioning: [../foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) §5 · Standalone `v3` Machine Contract: [../../voltagent/04-machine-and-stub.md](../../voltagent/04-machine-and-stub.md)

---

## 1. Why `env_generation` and `snapshot_outdated` Were Moved Out of VoltAgent Core

Earlier drafts placed two Dify publishing-workflow fields directly onto `voltagent_machines` and `AdmissionResult`:
- `env_generation: int` (originating from Dify v2 Workflow's `session_generation`, distinguishing routine Console config publishes from breaking environment rebuilds);
- `snapshot_outdated: bool` (formerly `home_outdated`, a mutable derived cache flag indicating that an Agent's latest published `Snapshot` differed from the snapshot that initialized an existing `Machine`).

Auditing ownership boundaries showed neither field belongs in VoltAgent core:
1. **`voltagent_machines.base_snapshot_id` is already the authoritative fact**: Any host (Dify or otherwise) can compare `machine.base_snapshot_id != agent.active_snapshot_id` at read or admission time without mutating a redundant `snapshot_outdated` boolean in VoltAgent PostgreSQL;
2. **Breaking environment rebuilds are a host lifecycle policy, not a `v3` schema field**: `v3` already provides the exact atomic primitives needed to rotate a `Machine` (`POST /v3/machines/{old_id}/retire` + `POST /v3/resource-groups/{rg_id}/machines(source={"kind": "snapshot", "snapshot_id": new})` + `POST /v3/threads/{thread_id}/machines`). Encoding Dify's `env_generation` release policy inside `voltagent_machines` leaked Dify's Console Publish / BuildDraft workflow into VoltAgent.

---

## 2. Authoritative Dify-Side Ownership (`api/`)

Dify `api/` continues to own `env_generation` on `AgentConfigSnapshot` (see [../foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) §5) and drives `v3` using standard `v3` APIs:

| Release Scenario in Dify | How Dify `api/` Uses Clean `v3` |
| --- | --- |
| **Routine `Agent` config publish (same `env_generation`, optional new `Snapshot`)** | 1. `wake-admission` returns the new `active_config_snapshot_id`, triggering VoltAgent's `upgrade_on_turn_boundary` for control-plane settings;<br/>2. Existing mounted `Machine`s are **not** recreated; Dify UI computes `outdated = (machine.base_snapshot_id != agent.active_snapshot_id)` dynamically for Console display; newly created `Machine`s receive `source={"kind": "snapshot", "snapshot_id": agent.active_snapshot_id}`. |
| **Breaking environment upgrade (`env_generation` incremented or user clicks "Rebuild Machine")** | Dify `api/` detects `session.env_generation < agent.env_generation` (tracked in `api` DB / `agent_v3_sessions`) and explicitly rotates the `Machine` via standard `v3` endpoints: `POST /v3/machines/{old_id}/retire` -> `POST /v3/resource-groups/{rg_id}/machines` -> `POST /v3/threads/{thread_id}/machines`. `v3` automatically invalidates any `machine_local` OAR Checkpoint on the retired machine and rebuilds cleanly via `Channel Replay Projection`. |
