# Designs Moved Back from VoltAgent to Dify (`moved_from_voltagent/`)

Back to Dify Integration Overview: [../README.md](../README.md) · Global Overview: [../../README.md](../../README.md) · Standalone VoltAgent Core: [../../voltagent/README.md](../../voltagent/README.md)

---

## Purpose

This directory collects design capabilities that were originally drafted inside the host-agnostic [design/voltagent/](../../voltagent/README.md) runtime specification, but were subsequently **moved back into Dify host ownership** (`api/` DB / orchestration layer) to keep VoltAgent minimal, single-owner, and free of host-specific orchestration or release-management state.

Each document here records:
1. Why the capability does not belong in VoltAgent core;
2. Where its authoritative state and single-write ownership live inside Dify (`api/`);
3. How Dify interacts with the clean VoltAgent runtime primitives (`POST /v3/*`, `WS /v3/stream`, `AdmissionProvider`, `ActorCallbackSink`) to deliver the same end-to-end feature without leaking Dify entities into VoltAgent's PostgreSQL schema.

---

## Inventory

| Document | Original Artifact | Moved Dify Owner | Summary |
| --- | --- | --- | --- |
| [actor-links.md](./actor-links.md) | `v3_actor_links` table + `POST/DELETE /v3/actor-links` API | Dify `api` DB (`agent_actor_links` / `WorkflowRun` orchestration ledger) | Cross-engine `Thread <-> WorkflowRun` parent-child invocation graph, cascading `cancel`, and `ActorCallbackSink` correlation owned solely by Dify `api/` |
| [enterprise-backend-and-v2-migration.md](./enterprise-backend-and-v2-migration.md) | `enterprise.py` backend + Dify v2 migration notes (`protocols.py`, `agent-stub`, `shellctl`, `compaction.py`, `event_coalescer.py`, `DIFY-SEC-05`) | Dify integration package & migration docs | Proprietary `EnterpriseMachineBackend` registered into VoltAgent's pluggable `MachineBackend` registry, plus code-level cutover notes from legacy Dify v2 `dify-agent` |
| [release-env-generation.md](./release-env-generation.md) | `voltagent_machines.env_generation` & `voltagent_machines.snapshot_outdated` (formerly `home_outdated`) + `AdmissionResult.env_generation` | Dify `api` DB (`AgentConfigSnapshot` & `agent_v3_sessions`) | Console publish-time `env_generation` machine rotation policy and dynamically computed `base_snapshot_id` staleness indicator |
| [config-version-policy-and-agent-identity.md](./config-version-policy-and-agent-identity.md) | `config_version_policy` (`upgrade_on_turn_boundary \| pinned`), `pinned_config_snapshot_id`, `active_config_snapshot_id`, mandatory `agent_id`, and `tombstones(scope_type="agent")` | Dify `api` DB (`Agent`, `AgentConfigSnapshot`, `agent_v3_sessions`) & `wake-admission` | Host-side Draft/Published config version resolution & pinning policy, first-class Agent identity, and Agent-to-`ResourceGroup` tombstone fan-out (VoltAgent retains only optional opaque `profile_id`, `last_config_hash`, and `namespace \| resource_group` tombstones) |
