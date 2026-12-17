# Moved from VoltAgent: Dify `Enterprise` Machine Backend & v2 Migration Deltas

Back to Moved-from-VoltAgent Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Standalone `v3` Machine Contract: [../../voltagent/04-machine-and-stub.md](../../voltagent/04-machine-and-stub.md) · OpenSOL Shared Runtime: [../../voltagent/07-machine-opensol-and-transport.md](../../voltagent/07-machine-opensol-and-transport.md)

---

## 1. Why This Was Moved Out of `design/voltagent/`

Earlier drafts of `design/voltagent/` embedded two Dify-specific topics directly inside the host-agnostic runtime docs:
1. Dify's proprietary **`Enterprise` Sandbox Gateway backend** (`dify-agent/src/dify_agent/runtime_backend/enterprise.py`);
2. Code-level migration deltas from Dify's legacy **v2 `dify-agent` / `dify-agent-runtime` codebase** (`protocols.py`, `local.py`, `e2b.py`, `openshell.py`, `compaction.py`, `event_coalescer.py`, `close_tool_admission()`, `agent-stub`, `/difyctl/*`, and `shellctl`).

In clean VoltAgent, standard multi-backend sandboxes are provided by the host-agnostic generic `OpenSolMachineRuntime` (`packages/opensol`, capability-driven with zero vendor hardcoding), while `MachineBackend` remains an open pluggable registry. Dify's proprietary `EnterpriseMachineBackend` and Dify v2 migration notes therefore belong here in `voltagent_dify_integration/`.

---

## 2. Dify Proprietary `EnterpriseMachineBackend` Plugin

Dify registers `EnterpriseMachineBackend` (`backend_type = "enterprise"`) into VoltAgent's pluggable `MachineBackend` registry at startup (via Dify's integration package):

| Aspect | Dify `EnterpriseMachineBackend` Behavior (`enterprise.py`) |
| --- | --- |
| **`create_machine` / `acquire`** | Transparently wakes sleeping instances via Gateway `health()`; starts an in-memory `_keepalive` loop (every 60s) during `MachineLease` ownership to refresh the Enterprise Gateway inactivity timer |
| **`release`** | Stops `_keepalive` and closes the local client/tunnel; **never forces a hard `pause`** — delegates dormancy entirely to Enterprise Gateway's native inactivity TTL |
| **Unilateral Expiry (`MachineLostError`)** | When the Enterprise Gateway returns `sandbox_expired`, `acquire()` maps it honestly to `MachineLostError` instead of silently creating a blank sandbox |
| **`keep_awake`** | Pushes an extended timeout to Enterprise Gateway (capped by `max_keep_awake_seconds`) or refreshes keepalive via lightweight Worker sweeps until `voltagent_machines.awake_until` |
| **Tier 2 Forward Data Plane** | Dials the Machine daemon (embedding `packages/voltagent-machine`) inside the Enterprise sandbox through the Enterprise Gateway proxy endpoint |

---

## 3. Dify v2 (`dify-agent` / `dify-agent-runtime`) -> `v3` Migration Reference

For teams migrating from Dify's legacy v2 codebase to VoltAgent, the code-level cutovers previously referenced inline in `design/voltagent/` are recorded here:

| Legacy Dify v2 Artifact | Disposition in VoltAgent + `voltagent_dify_integration` |
| --- | --- |
| `dify-agent/Dockerfile` single-process `uvicorn` + in-process `RunScheduler` | Replaced by `apps/voltagent/server` (`MODE=gateway \| worker \| all`) with PG `SKIP LOCKED` + `Lease/Fencing Token` |
| `dify-agent/src/dify_agent/runtime_backend/protocols.py` (`existing_workspace_ref`, `workspace_ref`, `destroy_workspace`, `ExecutionBindingAllocation`, `SharedWorkspaceUnsupportedError`, `WorkspacePreservationUnsupportedError`) | Dropped completely; replaced by flat `ResourceGroup` + logical `Machine` (`managed \| attached`) + unified `Fork`/`Snapshot` contract ([voltagent/04](../../voltagent/04-machine-and-stub.md)) |
| `dify-agent/src/dify_agent/runtime_backend/{local,e2b,openshell}.py` | Replaced by VoltAgent's shared generic `OpenSolMachineRuntime` ([voltagent/07](../../voltagent/07-machine-opensol-and-transport.md)); Dify's `enterprise.py` stays as a Dify-registered `MachineBackend` plugin (§2) |
| `dify-agent/src/dify_agent/agent_stub/tunnel/` & `dify-agent-runtime/internal/tunnel/tunnel.go` | Pure Reverse-H2 transport extracted into the reusable Go library `packages/voltagent-machine` (embedded into host Machine executables such as Kapy's `apps/kapy/daemon` -> `kapy` or a Dify-packaged daemon); all legacy `shellctl` `/v1/jobs/*`, `tmux.go`, SQLite job ledger, and `agent-stub` business logic (`/agent-stub/*`, `/difyctl/*`, JWE `channel_mode="direct"`, `/_catalog`, `/_version`) are excluded from VoltAgent. Dify mounts its reverse OpenAPI routes (`/difyctl` -> `/openapi/v1/*`) via VoltAgent's pluggable `/host/*` ASGI hook |
| `dify-agent/src/dify_agent/runtime/compaction.py` (`TieredCompaction`) | Concepts carried forward in VoltAgent `TieredCompaction` (`ClearToolResults(exclude_tools={"reply_to", "deliver_draft"})` + boundary-only `SummarizingCompaction`) |
| `dify-agent/src/dify_agent/runtime/event_coalescer.py` & `close_tool_admission()` | Concepts carried forward in `voltagent-worker` delta coalescing (100ms / 4096 chars) and cooperative cancel tool-admission closing |
| `DIFY-SEC-05` (no credentials in Machine env/disk) | Satisfied natively by VoltAgent's zero-static-credentials `TunnelContext` memory model (**LD-6**) |
