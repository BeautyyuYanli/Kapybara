# Layer 2 (03): OpenAPI v3 Ecosystem, Direct Managed `Machine` Experience, and Future Persistent Machines

Back to Overview: [../../README.md](../../README.md) · Layer 2 Overview: [./README.md](./README.md) · Layer 1 Auth Baseline: [../foundation/01-host-adapter-and-auth.md](../foundation/01-host-adapter-and-auth.md) · Kaly Machine Contract: [../../kaly/04-machine-and-sandbox.md](../../kaly/04-machine-and-sandbox.md) · Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-7 / LD-8 / LD-12**)

---

## 1. `/openapi/v1` v3 Route Extensions and PAT Model Gaps (LD-8)

Layer 2 opens the full OpenAPI contract built around `Agent` / Dify `Room` / `Participant` / `Machine` / async `Workflow` for external integrators and cross-Agent orchestration:
- **`api/controllers/openapi/app_run.py`**: Add `AppMode.AGENT` and v3 endpoints (`Room` / `Participant` / `Machine` / async `spawn_workflow` & `resume_workflow`).
- **`PersonalAccessTokenPolicy`**: Declare least-privilege PAT policies explicitly on every new v3 OpenAPI endpoint.
- **`api/models/personal_access_token.py`**: Extend `pat_resource_type` CHECK constraint via Alembic migration to include `'agent'` for standalone Roster Agents.

All `/openapi/v1` invocations continue enforcing live `PAT explicit scopes ∩ issuer live RBAC & membership` alongside dual-principal auditing (`authority` + `initiator`).

---

## 2. Direct Managed `Machine` Product Experience (LD-7)

Dify exposes Kaly's Tier-1 OpenSOL `Machine` primitives cleanly across Console, permission-gated WebApp, and OpenAPI (with `api/` enforcing caller ownership before proxying to `kaly-gateway`):
- **Multi-machine M:N mounting**: `GET/POST/DELETE .../machines` mapping to Kaly `POST/DELETE /v3/threads/{id}/machines` (`alias`, `rw | ro`, same-`namespace`).
- **2-layer file transfer**: `POST .../machines/{id}/files/{read,write,upload,download}` backed by OpenSOL `Connection.transfer` and `ArtifactStore` pre-signed URLs (underlying physical online/dormant state stays 100% transparent).
- **Direct exec & bounded Layer-1 `keep_awake`**: `POST .../machines/{id}/exec` and `POST .../machines/{id}/keep-awake` (capped by `max_keep_awake_seconds`; overridden immediately on `retire`).
- **Single-machine `retire`, live `Fork`, and logical `Snapshot`**: Rebuilds or branches environments (`ForkFidelity`) without losing Dify Room history or `Thread` identity.

---

## 3. Reserved Evolution: `CallerScope`-Owned Persistent `Machine`s and Unified `Agent` Memory

1. **Cross-session persistent personal `Machine`s**: Mapped solely on `api/` as a long-lived `ResourceGroup` (`owner_type = CALLER_SCOPE`, `0` Threads, `1..N` persistent `Machine`s), mounted M:N across same-`namespace` Conversation `Thread`s after `api/` verifies matching `CallerScope`. Retiring a borrowing Conversation unmounts only and never destroys the personal `Machine`.
2. **Unified `Agent` Memory**: Owned strictly by `api/`-side `Agent` and consumed via tools during Turn execution; completely orthogonal to Kaly `Checkpoint`s, `Thread`s, and `Machine`s.
