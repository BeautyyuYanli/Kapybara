# Layer 1 - 01: `DifyHostAdapter`, Identity Isolation, Mandatory PAT Authorization, and Version Evolution

Back to Layer 1 Overview: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Global Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-6 / LD-8 / LD-9**)

---

## 1. `DifyHostAdapter`: Optional Python Entry-Point SPI Plugin

Because Dify routes LLM billing, managed files, and tracing through its internal Inner APIs, Dify loads a custom `DifyHostAdapter` via `KALY_INTEGRATION=dify` implementing Kaly's 5 outbound `Protocol`s ([../../kaly/05-interfaces.md](../../kaly/05-interfaces.md) §3):

| Kaly Outbound SPI | `DifyHostAdapter` Endpoint (`api/`) | Description |
| --- | --- | --- |
| **`AdmissionProvider`** | `POST /inner/api/agent/v3/wake-admission` | Live authorization on every wake/renewal (`purpose: wake \| renew`); resolves `CallerScope` and Dify config version pointers; issues short-lived credentials held strictly in Worker memory |
| **`ModelGateway`** | `POST /inner/api/agent/llm/invoke` | Routes through Dify's hosted-model and billing streaming LLM gateway |
| **`ArtifactStore`** | `POST /inner/api/agent/files/{upload,download}-request` | Binds immutable `artifact://` URIs to Dify's managed file service (`dify-file://<file_id>`) |
| **`ActorCallbackSink`** | `POST /inner/api/agent/v3/callbacks` | Receives durable Outbox deliveries from Kaly's `OutboundCallbackWorker` (`reply_committed`, `turn_ended`, `cancelled`, `interrupted`, `archived`, `admission_denied`) to persist Dify conversation/room replies and resume paused Workflows |
| **`TelemetrySink`** | `POST /inner/api/agent/tracing/batches` & `/inner/api/agent/sandbox-usage/*` | Streams OTel traces and billing/usage aggregations back to `api/` |

---

## 2. `Agent` Entity Identity and `api/`-Internal `CallerScope` Isolation

Dify maintains a strict three-layer isolation boundary without leaking host entities into Kaly:

| Layer | Owner & Scope | Isolation Contract |
| --- | --- | --- |
| **Layer 1: `Agent` (Entity Identity)** | `api/` DB (`tenant_id`, `agent_id`) | Persistent principal owning mandatory bound PAT (`difyctl_pat_id`), `AgentConfigSnapshot`s, `Snapshot` templates, and future unified Memory. Kaly receives only an optional opaque `profile_id = agent_id` tag. |
| **Layer 2: `CallerScope` (`api/`-Internal Only)** | `(tenant_id, agent_id, user_from, user_id)` | 100% encapsulated inside `api/` and edge auth; governs visible Conversations/Rooms, `agent_v3_sessions`, personal connections, admission, and revocation. Never leaks into Kaly schemas or APIs. |
| **Layer 3: Kaly `ResourceGroup` / `Thread` / `Machine`** | Kaly DB (`namespace = tenant_id`) | `api/` maps distinct `CallerScope`s to separate flat `ResourceGroup`s and enforces centralized `CallerScope` + RBAC authorization before calling Kaly's `POST /v3/threads/{id}/machines` or routing messages into `POST /v3/threads/{id}/inbox`. |

---

## 3. Mandatory Bound PAT (`AgentDifyctlPatService`) and Workspace RBAC (LD-8)

- **Authority semantics**: Effective authority equals `PAT explicit scopes ∩ PAT issuer's live Workspace RBAC and tenant membership`, keeping double-zero defaults (`workspace_mode="none", resource_mode="none"`) and restricting broad `all` scopes for public Agents.
- **Health gating & admin handover**: `wake-admission` verifies live `AgentDifyctlPatHealth` and fails closed with `403 admission_denied(reason="agent_pat_unhealthy")` on expiry/revocation/issuer offboarding; any authorized tenant admin can rotate and rebind via `AgentDifyctlPatService.issue_or_rotate` without disrupting existing `ResourceGroup`s.
- **Dual-principal auditing**: Audit logs record both `authority(pat_id, pat_owner_account_id)` and `initiator(user_from, user_id)`.
- **Management-plane permissions**: Fully reuses `RBACResourceScope.AGENT` and `AgentBehindApp` rules.

---

## 4. `wake-admission` and Dual-Path Real-Time Revocation Push (LD-6)

1. **`POST /inner/api/agent/v3/wake-admission`**: Kaly sends `(namespace=tenant_id, resource_group_id, thread_id, profile_id=agent_id, last_config_hash, purpose)`. Dify resolves `CallerScope` and version policy locally from `agent_v3_sessions`, validates live tenant/Agent/CallerScope/PAT health (never caching decisions), and returns `{config_hash, runtime_config, ephemeral_credentials, expires_at_epoch}` (`401/403/404` permanent denial -> Kaly drops pending inbox; `5xx` -> exponential backoff).
2. **Dual-path revocation push**: On member offboarding, RBAC change, PAT revocation, or Agent archival/deletion, `api/` (a) broadcasts revocation to the edge streaming tier to sever active client connections immediately, and (b) translates affected `CallerScope`s via `agent_v3_sessions` into `resource_group_ids` / `thread_ids` and calls Kaly's idempotent `POST /v3/revocations`.

---

## 5. Dify-Owned Config Version Pointer & `env_generation` (LD-9)

Dify owns `AgentConfigSnapshot`, `active_config_snapshot_id`, `config_version_policy` (`upgrade_on_turn_boundary | pinned`), and `env_generation` entirely inside `api/` (see [../moved_from_kaly/config-version-policy-and-agent-identity.md](../moved_from_kaly/config-version-policy-and-agent-identity.md) and [../moved_from_kaly/release-env-generation.md](../moved_from_kaly/release-env-generation.md)). Routine config publishes update `runtime_config` at turn boundaries without recreating active `Machine`s.
