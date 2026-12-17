# Dify Agent Config Version Policy & First-Class Agent Identity (`moved_from_voltagent/`)

Back to Moved-from-VoltAgent Index: [README.md](./README.md) · Dify Foundation 01: [../foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) §5 · VoltAgent Agent Loop: [../../voltagent/02-agent-loop.md](../../voltagent/02-agent-loop.md) §6 · VoltAgent SPI Contracts: [../../voltagent/05-interfaces.md](../../voltagent/05-interfaces.md) §3

---

## 1. Why These Capabilities Moved Out of VoltAgent Core

Earlier drafts of VoltAgent embedded two Dify-originated product concepts directly inside `voltagent_threads`, `voltagent_tombstones`, and `AdmissionProvider`:

1. **Config version release & pinning policy (`config_version_policy: upgrade_on_turn_boundary | pinned`, `pinned_config_snapshot_id`, `current_config_snapshot_id`, `active_config_snapshot_id`)**:
   - Originated from Dify's App Draft / Published `AgentConfigSnapshot` state machine and Workflow / Evaluation version pinning.
   - Redundant inside VoltAgent: VoltAgent already calls `AdmissionProvider.admit(...)` on every Turn wake, approved `PendingAction` execution, and long-turn renewal to fetch the effective Turn configuration. Whether a given `Thread` tracks a mutable "latest published" pointer or remains pinned to an immutable snapshot version is a 100% host-side resolution rule inside `AdmissionProvider`.
   - VoltAgent core only needs three runtime-intrinsic mechanisms: (a) **intra-turn config lock** (never switching mid-turn, including `steer`), (b) **turn-boundary change detection** via `voltagent_threads.last_config_hash` (`config_changed` audit event + `PendingAction` re-validation), and (c) **cross-provider history sanitization** when the model provider family changes between turns.
2. **Mandatory immutable `agent_id` & `tombstones(scope_type="agent")`**:
   - "Agent as a managed versioned product asset with its own lifecycle and purge scope" is a host control-plane entity (e.g., Dify `Agent` + `AgentConfigSnapshot` + bound PAT).
   - VoltAgent weakens this to an **optional opaque `profile_id: str | None`** tag on `voltagent_threads` (purely for host correlation, multi-agent routing labels, and telemetry attribution) and narrows `voltagent_tombstones` strictly to VoltAgent's own resource scopes: **`namespace | resource_group`**.

---

## 2. Authoritative Ownership in Dify (`api/`)

Dify `api/` retains full single-write ownership of Agent assets, version pinning, and Agent-scoped purge resolution:

| Concern | Authoritative Dify Owner (`api/` DB) | How Dify Interacts with VoltAgent |
| --- | --- | --- |
| **Agent asset identity (`agent_id`) & Draft/Published snapshots** | `Agent`, `AgentConfigDraft`, `AgentConfigSnapshot` (`active_config_snapshot_id`) | When creating a VoltAgent `Thread` (`POST /v3/threads`), Dify passes `profile_id = agent_id` as an opaque tag and records `(thread_id, resource_group_id, agent_id, config_version_policy, pinned_config_snapshot_id)` in `agent_v3_sessions` (or per-thread Dify binding table) |
| **Version policy (`upgrade_on_turn_boundary` vs. `pinned`)** | `agent_v3_sessions` / Dify `wake-admission` (`POST /inner/api/agent/v3/wake-admission`) | On every `AdmissionProvider.admit(namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose)` call (where Dify maps `namespace = tenant_id`), Dify resolves the Thread's policy locally:<br/>- `upgrade_on_turn_boundary`: resolves `Agent.active_config_snapshot_id` -> returns that snapshot's `config_hash` and `runtime_config`;<br/>- `pinned`: validates and returns the pinned `AgentConfigSnapshot`'s `config_hash` and `runtime_config` |
| **Agent deletion / physical purge** | Dify `api/` deletion workflow | Instead of `POST /v3/tombstones(scope_type="agent")`, Dify queries `agent_v3_sessions` for all `resource_group_id`s belonging to the deleted `agent_id`, executes `retire`, and submits `POST /v3/tombstones(scope_type="resource_group", scope_id=...)` per affected `ResourceGroup` |

---

## 3. Runtime Guarantees Preserved End-to-End

Moving policy ownership to Dify loses zero runtime guarantees:
- **Zero mid-turn drift**: VoltAgent locks `AdmissionResult.runtime_config` for the entire Turn (including mid-turn `steer`).
- **Auditable version transitions**: When Dify's `wake-admission` returns a new `config_hash` (e.g., after an Agent publish under `upgrade_on_turn_boundary`), VoltAgent detects `config_hash != voltagent_threads.last_config_hash`, updates `last_config_hash`, appends `config_changed(from_hash, to_hash)` to `voltagent_thread_events`, re-validates queued `PendingAction`s (`rejected_by_config_change` / `tool_removed_in_new_config`), and strips provider-private fields if the model provider changed.
- **No accidental `Machine` destruction**: Updating the default `Snapshot` seed in `runtime_config` never recreates existing `Machine`s; Dify continues handling breaking environment upgrades via [release-env-generation.md](./release-env-generation.md).
