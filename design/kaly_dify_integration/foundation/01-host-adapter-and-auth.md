# Layer 1 - 01: `DifyHostAdapter`, Identity Isolation, Mandatory PAT Authorization, and Version Evolution

Back to Layer 1 Overview: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Kaly Core Concepts: [../../v3/concepts.md](../../kaly/concepts.md) · Global Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-6 / LD-8 / LD-9**)

---

## 1. `DifyHostAdapter`: Implementing the 5 Outbound Kaly SPIs

The `dify-agent` v3 core is decoupled from Dify business paths (see [../../v3/05-interfaces.md](../../kaly/05-interfaces.md) §3). In Dify integration mode, the built-in `DifyHostAdapter` maps the 5 outbound SPIs onto a clean dichotomy -- **"Infrastructure Inner API (`X-Inner-Api-Key`) vs. Product Capability OpenAPI (`agent-stub` -> `/openapi/v1/*`)"**:

| `v3` Outbound SPI | `DifyHostAdapter` Endpoint (`api/`) | Description |
| --- | --- | --- |
| **`AdmissionProvider`** | New `POST /inner/api/agent/v3/wake-admission` | Performs real-time authorization on every wake-up or long-turn lease renewal (`purpose: wake \| renew`); resolves `CallerScope` and config version pointers; issues short-lived credentials held exclusively in Worker memory (see §4.1) |
| **`ModelGateway`** | Reuse `POST /inner/api/agent/llm/invoke` | Routes through Dify's existing hosted-model and billing streaming LLM gateway (`api/controllers/inner_api/agent/llm.py`) |
| **`ArtifactStore`** | Reuse `POST /inner/api/agent/files/{upload,download}-request` | Binds the generic `artifact_uri` to Dify's managed file scheme `dify-file://<file_id>` (`api/controllers/inner_api/agent/files.py`) |
| **`ActorCallbackSink` & Tool Tunnel** | New `POST /inner/api/agent/v3/actor-callbacks` (enabled for Layer 2 bidirectional Workflow)<br/>Reuse embedded `agent-stub` reverse tunnel -> `/openapi/v1/*`<br/>Reuse `POST /inner/api/agent/knowledge/{prepare,investigations}` | `dify-agent difyctl` inside a `Machine` and product tools inside the Worker call `/openapi/v1/*` through the `agent-stub` reverse tunnel carrying an in-memory short-lived `dpat_`; KnowledgeFS continues to use its existing Inner API |
| **`TelemetrySink`** | Reuse `POST /inner/api/agent/tracing/batches` and `/inner/api/agent/sandbox-usage/*` | Streams Dify application-level OTel Traces and Billing / Monitoring usage aggregations back to `api/` |

---

## 2. `Agent` Entity Identity and the `api/`-Internal `CallerScope` Isolation Model

In Dify (`api/models/agent.py`), an **`Agent` is itself a real, persistent entity (Entity Identity)**, not a stateless static configuration template (static versioned parameters are merely the `AgentConfigSnapshot` it owns). An `Agent` possesses identity attributes, RBAC principal ownership, a mandatory bound PAT credential, a versioned config pointer, `Snapshot` templates, and a future unified Memory system attached to it.

In a central server-side Agent scenario, all users logically converse with the same `Agent`, yet each user's conversation context and logical `Machine` must remain strictly isolated. The `api/` side establishes a three-layer isolation model and strictly distinguishes **Caller (who is talking to the Agent)** from **Authority (whose credentials the Agent uses to call Dify resources)**:

```mermaid
flowchart TB
    AG["Layer 1: Agent Entity Identity (api DB)<br/>agents: identity, mandatory bound PAT (difyctl_pat_id)<br/>active_config_snapshot_id -> AgentConfigSnapshot, Snapshot, future unified Memory"]
    CS1["Layer 2: CallerScope (User A - api/ and api_websocket only)<br/>(tenant_id, agent_id, account/end-user, user_A)<br/>Manages Conversation, agent_v3_sessions, personal connections, auth & revocation"]
    CS2["Layer 2: CallerScope (User B - api/ and api_websocket only)<br/>(tenant_id, agent_id, account/end-user, user_B)<br/>Manages Conversation, agent_v3_sessions, personal connections, auth & revocation"]
    RG1["Layer 3: v3 ResourceGroup A (v3 DB - no user concept)<br/>Channels / Threads (agent_id) / Machines (orthogonal M:N within tenant namespace; api/ enforces CallerScope)"]
    RG2["Layer 3: v3 ResourceGroup B (v3 DB - no user concept)<br/>Channels / Threads (agent_id) / Machines (orthogonal M:N within tenant namespace; api/ enforces CallerScope)"]

    AG --> CS1
    AG --> CS2
    CS1 --> RG1
    CS2 --> RG2
```

| Layer | Entities & Ownership | Unique Key / Scope | Responsibilities & Isolation Constraints |
| --- | --- | --- | --- |
| **Layer 1: `Agent` (Entity Identity)** | `Agent` + `AgentConfigSnapshot` + `Snapshot` (`api/models/agent.py`) + future unified Memory | `tenant_id`, `agent_id` | Real, persistent server-side principal identity; `api/` holds sole write ownership (`DIFY-EXT-02`), while `v3` holds only an opaque `agent_id` reference |
| **Layer 2: `CallerScope` (`api/`-Internal Only)** | Logical value object (no dedicated heavy table in Phase 1) | `(tenant_id, agent_id, user_from, user_id)` | **100% encapsulated inside `api/` and `api_websocket`; strictly prohibited from leaking into Kaly schemas or protocols.** Aligns with `DifyRunContext(user_from: account | end-user, user_id)` to scope visible `Conversation` / `WorkflowRun` / `agent_v3_sessions`, personal connections (such as `InstalledAppConnectionConfiguration`), admission, and revocation boundaries; also reserves the attachment point for future Layer 2 per-caller long-lived `CALLER_SCOPE` `ResourceGroup`s |
| **Layer 3: Kaly Execution Resource Group** | `ResourceGroup` + `Channel` + `Thread` + `Machine` | Host mapping on the `api/` side (Dify maps `tenant_id -> namespace`; Kaly enforces `namespace` as its sole isolation boundary, while `ResourceGroup` is strictly a lifecycle reclamation & credit identifier) | `api/` assigns distinct `CallerScope`s to separate `ResourceGroup`s and enforces all cross-`CallerScope` authorization before calling Kaly's `POST /v3/channels/{id}/members` or `POST /v3/threads/{id}/machines` |

### 2.1 `api/`-Side Ownership Enforcement Guards

Following the runtime invariants in [../../v3/concepts.md](../../kaly/concepts.md) §2 and §5, the `api/` side enforces three concrete guardrails:
1. **Primary addressing key is `thread:<thread_id>`, never `agent:<agent_id>`**: A single `Agent` can serve many users concurrently and even run multiple concurrent `Thread`s within the same `ResourceGroup`; the product layer is responsible for resolving display names to the target `thread:<thread_id>`;
2. **Three-layer state orthogonality and one-way cascading**: `Agent` owns long-term identity, PAT, snapshots, and future cross-session unified Memory; `Channel` owns its lossless room history; `Thread` is a standalone logical execution identity joined `M:N` to `Channel`s (its internal `Checkpoint` is disposable and deterministically rebuildable from `kaly_thread_events`). Retiring a single `Thread`, `Channel`, or `ResourceGroup` does not affect the `Agent` itself; conversely, archiving an `Agent` blocks new wake-ups, and hard-deleting an `Agent` resolves to affected `resource_group_id` tombstones for cascading cleanup;
3. **Centralized `api/` domain guard for cross-group edges**: Because Kaly is unaware of `CallerScope` and enforces `namespace` (`tenant_id`) as its sole isolation boundary, any cross-group `Machine` mount (`POST /v3/threads/{id}/machines`) or cross-group `Channel` membership (`POST /v3/channels/{id}/members`) must pass centralized `CallerScope` and RBAC authorization in `api/`, strictly preventing cross-user mis-mounts or unauthorized room joins.

---

## 3. Central Server-Side Agent Authorization Model: Mandatory Bound PAT and Workspace RBAC (LD-8)

### 3.1 Mandatory Bound PAT (Reusing `AgentDifyctlPatService`)

At this stage, v3 does not introduce a separate machine-account table; instead, it **directly reuses Dify's existing Agent-bound PAT mechanism** (`Agent.difyctl_pat_id` / `Agent.difyctl_pat_encrypted` and `api/services/agent/difyctl_pat_service.py:AgentDifyctlPatService`):

1. **Authority semantics (scoped PAT issued on behalf of the issuer)**:
   - An Agent's permission to call Dify resources via `/openapi/v1` is strictly the **real-time effective intersection** of the bound PAT (`dpat_`)'s explicitly selected workspace/resource scopes and the PAT owner `Account`'s real-time RBAC permissions and tenant membership (see `openspec/specs/openapi-auth/spec.md`);
   - **Does not inherit the creator's full Admin privileges**: Continues to use the double-zero default in `AgentDifyctlPatService.issue_or_rotate` (`workspace_mode="none", resource_mode="none"`), requiring explicit selection of minimal resources (`selected`);
   - **Public Agent guardrails**: For Agents exposed to public WebApps or external EndUsers, `api/` validation and product configuration should prohibit or strongly warn against binding broad `all`-scoped PATs, mitigating Confused Deputy privilege escalation risks.
2. **Mandatory gating and admin handover**:
   - Any central server-side Agent enabled for Kaly runtime **must have a valid PAT configured**: an initial double-zero-scope PAT is automatically issued upon Agent creation, and `AgentDifyctlPatHealth` is verified before publishing, enabling, or authorizing external resources;
   - If the PAT expires, is revoked, or becomes unhealthy because the original creator left the workspace (`AgentDifyctlPatHealth` abnormal), `wake-admission` fails closed immediately with `admission_denied(reason="agent_pat_unhealthy")`;
   - Any other authorized tenant administrator can atomically rotate and rebind a new PAT via the existing `AgentDifyctlPatService.issue_or_rotate` to take over service ownership, preventing service outages upon staff departure.
3. **Caller isolation, dual-principal auditing, and decoupled evolution**:
   - External calls triggered by different users share the Agent's bound PAT as the Authority, while conversation context and `Machine`s remain strictly isolated in separate `ResourceGroup`s mapped per `CallerScope`;
   - Audit logs record both `authority(pat_id, pat_owner_account_id)` and `initiator(user_from, user_id)`;
   - For intra-tenant `Account` access, an optional "intersect with the current caller's real-time permissions" mode can be layered on later as needed; if Dify later upgrades to a first-class `AgentServicePrincipal`, the `v3`-side protocol requires zero breaking changes.

### 3.2 Reusing Existing Workspace RBAC

- **Management-plane permissions**: Fully reuses `RBACResourceScope.AGENT` (`openspec/specs/workspace-rbac/spec.md`: `AGENT_CREATE` / `AGENT_EDIT` / `AGENT_PREVIEW` / `AGENT_RELEASE_AND_VERSION` / `AGENT_ACCESS_POINT_MANAGE` / `AGENT_LOG_MANAGE`, etc.) and `AgentBehindApp` rules;
- **Data-plane permissions**: Reuses the real-time verification chain in `api/controllers/openapi/auth/personal_access.py` (`DIFY-SEC-03/04`).

---

## 4. `wake-admission` and Dual-Path Real-Time Revocation Push (LD-6)

### 4.1 `POST /inner/api/agent/v3/wake-admission`

Exposed to `kaly-worker` (protected by `X-Inner-Api-Key`) as the Dify implementation of the `AdmissionProvider` SPI:

1. **Admission verification chain (decisions are never cached, satisfying `DIFY-SEC-03`)**:
   - The Worker passes only `(namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose)` (where Dify maps `namespace = tenant_id` and `profile_id = agent_id`); `api/` queries `agent_v3_sessions` locally by `resource_group_id` / `thread_id` to resolve the owning **`CallerScope`**, `agent_id`, and Dify-owned version policy (`upgrade_on_turn_boundary` vs. `pinned`, see [../moved_from_kaly/config-version-policy-and-agent-identity.md](../moved_from_kaly/config-version-policy-and-agent-identity.md)) (dynamically spawned Subagents in the same group resolve via their parent `resource_group_id`);
   - Verifies `tenant_id`, `Agent` status, and deletion fences in real time;
   - Verifies the resolved `CallerScope` in real time (e.g., intra-tenant `Account` membership, WebApp `AccessMode` toggle);
   - Decrypts and validates the real-time `AgentDifyctlPatHealth` of the bound PAT;
   - Resolves the version policy (`upgrade_on_turn_boundary` vs. `pinned`, see §5) and loads the effective `AgentConfigSnapshot`.
2. **Response contract**:
   - Allowed: returns the effective `config_hash` (e.g., `AgentConfigSnapshot.id`), `runtime_config` (including optional default `Snapshot` creation `source`), and short-lived runtime credentials with a 15-30 minute TTL (held exclusively in Worker memory); Dify tracks `env_generation` on `api` side per [../moved_from_kaly/release-env-generation.md](../moved_from_kaly/release-env-generation.md);
   - Permanent denial (`401/403/404` + `reason`, such as `agent_pat_unhealthy` / `member_removed` / `agent_archived` / `tombstoned`): instructs the Worker to terminate and drop this delivery, never retrying indefinitely;
   - Transient error (`5xx`): retried by the Worker with bounded exponential backoff.

### 4.2 Dual-Path Real-Time Revocation Push (`DIFY-SEC-04`)

When **a member leaves a tenant, Workspace RBAC changes, a PAT/API Key is revoked, an Agent is archived/deleted, or WebApp access is disabled**, `api/` triggers two idempotent pushes (synchronously or asynchronously) after committing the transaction:

1. **Push to `api_websocket` (frontend connection side)**: Broadcasts the revocation scope (`tenant_id` / `account_id` / `token_id` / `resource_group_id` / `channel_id`) over `api`'s internal Redis event channel; `api_websocket` immediately terminates affected client WebSockets (`4003 permission_revoked`) and sends `unsubscribe` upstream (see [03-ws-edge-and-deployment.md](./03-ws-edge-and-deployment.md) §1.3);
2. **Push to `kaly-gateway` (runtime side)**: `api/` first queries local `agent_v3_sessions` to translate affected `CallerScope`s into active `resource_group_ids` / `thread_ids`, then calls `POST /v3/revocations` via a retryable task to nudge Workers to immediately abort or re-verify affected running `Thread`s (Kaly remains completely unaware of user dimensions throughout).

---

## 5. Smooth Config Version Release Pointer and `env_generation` (LD-9; Dify-Owned Policy)

Following Dify's existing Workflow / Chatflow version evolution pattern (`api/services/workflow_service.py`, `api/services/app_generate_service.py`, `api/core/app/apps/advanced_chat/app_runner.py`), Dify owns the entire release-pointer and pinning state machine on `api/` (see [../moved_from_kaly/config-version-policy-and-agent-identity.md](../moved_from_kaly/config-version-policy-and-agent-identity.md)):

1. **Immutable snapshots and release pointer**: Continues to use immutable `AgentConfigSnapshot`s plus a mutable release pointer `active_config_snapshot_id`; drafts (`AgentConfigDraft`) remain isolated and never affect live `Thread`s;
2. **`wake-admission` version resolution**:
   - `upgrade_on_turn_boundary` (default for central persistent conversations): returns the latest `active_config_snapshot_id` on each new Turn, while strictly locking the version within a single Turn (including `steer`);
   - `pinned` (Workflow nodes, evaluations, and explicit snapshot-pinned invocations): validates and returns the pinned snapshot;
3. **Explicit `env_generation` field (owned strictly by Dify `api/`, see [../moved_from_kaly/release-env-generation.md](../moved_from_kaly/release-env-generation.md))**: Supports an explicitly incremented `env_generation` field on `AgentConfigSnapshot` / the release model (inspired by v2 Workflow `session_generation`), distinguishing between "routine release (do not destroy/recreate existing `Machine`s; compute staleness from `machine.base_snapshot_id`)" and "breaking environment upgrade (explicitly rotate `Machine`s to the new generation via Kaly's `retire` + `create` + `mount` APIs)".
