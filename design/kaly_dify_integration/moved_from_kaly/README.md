# Designs Moved Back from Kaly to Dify (`moved_from_kaly/`)

Back to Dify Integration Overview: [../README.md](../README.md) · Global Overview: [../../README.md](../../README.md) · Standalone Kaly Core: [../../kaly/README.md](../../kaly/README.md)

---

## Purpose

This directory collects host-specific capabilities kept strictly outside the host-agnostic [design/kaly/](../../kaly/README.md) foundational runtime so Kaly remains minimal, single-owner, and free of host orchestration, room/chat routing, or release-management state.

---

## Inventory

| Document | Dify Owner | Summary |
| --- | --- | --- |
| [actor-links.md](./actor-links.md) | Dify `api` DB (`agent_actor_links`) | Cross-engine `Thread <-> WorkflowRun` / Subagent parent-child invocation graph, cascading `cancel`, and callback correlation |
| [config-version-policy-and-agent-identity.md](./config-version-policy-and-agent-identity.md) | Dify `api` DB (`Agent`, `AgentConfigSnapshot`, `agent_v3_sessions`) | Host-side Draft/Published config version pinning policy, first-class `agent_id`, and `Agent` -> `ResourceGroup` tombstone fan-out |
| [enterprise-backend-and-v2-migration.md](./enterprise-backend-and-v2-migration.md) | Dify integration package & migration docs | Proprietary `EnterpriseMachineBackend` plugin registered into Kaly's `MachineBackend` registry, plus legacy Dify v2 cutover notes |
| [release-env-generation.md](./release-env-generation.md) | Dify `api` DB (`AgentConfigSnapshot` & `agent_v3_sessions`) | Publish-time `env_generation` machine rotation policy and dynamically computed `base_snapshot_id` staleness check |
