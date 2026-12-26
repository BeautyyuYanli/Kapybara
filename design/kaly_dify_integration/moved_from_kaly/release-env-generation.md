# Moved from Kaly: Release `env_generation` & `snapshot_outdated` Policy

Back to Moved-from-Kaly Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Dify Host Adapter & Versioning: [../foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) §5 · Standalone Kaly Machine Contract: [../../kaly/04-machine-and-sandbox.md](../../kaly/04-machine-and-sandbox.md)

---

## 1. Why `env_generation` and `snapshot_outdated` Live Outside Kaly Core

1. **`kaly_machines.base_snapshot_id` is already the factual source of truth**: Any host computes `outdated = (machine.base_snapshot_id != agent.active_snapshot_id)` dynamically without mutating a redundant flag in Kaly PostgreSQL.
2. **Breaking environment rebuilds are a host lifecycle policy**: Kaly already provides atomic `POST /v3/machines/{old_id}/retire` + `POST /v3/resource-groups/{rg_id}/machines(source={"kind": "snapshot", "snapshot_id": new})` + `POST /v3/threads/{thread_id}/machines`.

---

## 2. Authoritative Dify-Side Ownership (`api/`)

- **Routine `Agent` publish (same `env_generation`)**: `wake-admission` returns the new `active_config_snapshot_id`; existing mounted `Machine`s are never recreated, and newly created `Machine`s receive the updated `Snapshot` source.
- **Breaking environment upgrade (`env_generation` incremented or user clicks "Rebuild Machine")**: Dify `api/` detects `session.env_generation < agent.env_generation` and rotates the `Machine` explicitly using Kaly's `retire` -> `create` -> `mount` endpoints; Kaly's `control_plane` `Checkpoint` stays unaffected while `<machine_state_update>` informs the model of the new mounted machine.
