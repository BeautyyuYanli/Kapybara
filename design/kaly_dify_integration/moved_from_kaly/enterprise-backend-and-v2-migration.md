# Moved from Kaly: Dify `Enterprise` Machine Backend & v2 Migration Deltas

Back to Moved-from-Kaly Index: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Standalone Kaly Machine Contract: [../../kaly/04-machine-and-sandbox.md](../../kaly/04-machine-and-sandbox.md) · OpenSOL Runtime: [../../kaly/06-opensol-machine-runtime.md](../../kaly/06-opensol-machine-runtime.md)

---

## 1. Dify Proprietary `EnterpriseMachineBackend` Plugin

Standard multi-backend sandboxes in Kaly run through the generic Tier-1 `OpenSolMachineRuntime` (`packages/opensol`), while `MachineBackend` remains an open pluggable registry. Dify registers its proprietary `EnterpriseMachineBackend` (`backend_type = "enterprise"`) via its custom integration package:
- **`create_machine` / `acquire`**: Transparently wakes sleeping Enterprise Gateway sandboxes via health check and maintains an in-memory keepalive during `MachineLease`;
- **`release`**: Stops local keepalive without forcing a hard `pause`;
- **`MachineLostError` & `keep_awake`**: Maps `sandbox_expired` honestly to `MachineLostError` and forwards bounded `keep_awake` extensions to Enterprise Gateway.

---

## 2. Legacy Dify v2 (`dify-agent`) -> Kaly v3 Cutover Reference

| Legacy Dify v2 Artifact | Disposition in Kaly + `kaly_dify_integration` |
| --- | --- |
| Single-process `uvicorn` + in-process `RunScheduler` | Replaced by `apps/kaly/server` (`MODE=gateway \| worker \| all`) with PG `SKIP LOCKED` + `Lease/Fencing` |
| `runtime_backend/protocols.py` detachable-workspace protocol | Replaced by flat `ResourceGroup` + logical `Machine` (`managed \| attached`) + unified `Fork`/`Snapshot` ([kaly/04](../../kaly/04-machine-and-sandbox.md)) |
| `runtime_backend/{local,e2b,openshell}.py` | Replaced by generic Tier-1 `OpenSolMachineRuntime` ([kaly/06](../../kaly/06-opensol-machine-runtime.md)); `enterprise.py` stays a Dify plugin |
| `agent-stub` / `shellctl` reverse tunnel & daemon jobs | Excluded from Kaly v3 core (**LD-13**); forward execution and file transfer use Tier-1 OpenSOL Layer 2/3 (`exec`, `Connection.transfer`, `ProcessManager`), while Worker calls Dify `/openapi/v1/*` and MCP servers directly using in-memory ephemeral credentials |
| `TieredCompaction` & `event_coalescer.py` & `close_tool_admission()` | Carried forward cleanly in Kaly's `pydantic-ai` loop (`ClearToolResults(exclude_tools={"reply"})`, 80ms observation delta coalescing, cooperative cancel) |
| `DIFY-SEC-05` (zero credentials in Machine env/disk) | Enforced natively by Kaly's zero-static-credentials memory model (**LD-6**) |
