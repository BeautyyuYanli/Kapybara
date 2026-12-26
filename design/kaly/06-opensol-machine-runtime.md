# Kaly Runtime Design 06: Generic Tier-1 OpenSOL Machine Runtime (`OpenSolMachineRuntime`)

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Machine Abstraction: [04-machine-and-sandbox.md](./04-machine-and-sandbox.md) · OpenSOL Upstream Design: [../opensol/README.md](../opensol/README.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-5 / LD-6 / LD-7 / LD-12 / LD-13**)

> **Scope**: Specifies the single generic, zero-hardcoding Tier-1 **`OpenSolMachineRuntime`** built into `apps/kaly/server/src/kaly/machine/` directly over `packages/opensol`. Tier-2 guest daemons (`packages/kaly-machine` / `apps/kapy/daemon`), Reverse-H2 transport, and Machine-hosted OAR harnesses are deferred out of the v3 core baseline (**LD-13**).

---

## 1. Layered Architecture and Boundaries

```mermaid
flowchart TB
    subgraph CP["Kaly Server (kaly-gateway Direct API & kaly-worker Loop / GC)"]
        AGG["Logical Machine Aggregate (PG kaly_machines & kaly_snapshots)<br/>• ownership_mode: managed | attached · 4 honest states<br/>• ResourceGroup ownership & same-namespace Thread M:N mounting<br/>• Transparent wake · Generalized Idle Stopper · Layer-1 keep_awake<br/>• Unified Fork + pure logical Snapshot (ForkFidelity)<br/>• Single-truth static MachineCapabilities projection"]
        LEASE["MachineLease & Pooled AsyncBackend<br/>Reuses opensol.AsyncBackend per (profile_id, credential_fingerprint)"]
        PROMPT["Capability Tool Catalog + Turn Prompt State Projector<br/>Frozen tools schema + <machine_state_update> Prompt deltas"]
        AGG --> LEASE
        AGG --> PROMPT
    end

    subgraph SUB["OpenSOL Infrastructure Primitives (packages/opensol · Rust + PyO3 · Strictly 3 Layers)"]
        L1["Layer 1: SandboxManager / Sandbox<br/>create / inspect / start / stop / delete / fork / [O1] set_timeout / [O2] expose_port"]
        L2["Layer 2: Connection<br/>Short exec / shell ([O4] max_output_bytes) + capability-gated transfer (file / archive stream)"]
        L3["Layer 3: ProcessManager (capability-optional)<br/>Pueue / Tmux / envd · Process / Output / Terminal"]
    end

    LEASE -- "Direct Layer 1/2/3 calls (Zero Guest Daemon · Zero Redis RPC)" --> SUB
```

Three strict boundary rules:
1. **Single forward infrastructure layer**: `packages/opensol` is the sole sandbox/execution primitive layer (zero control plane, honest capabilities); Kaly owns logical governance on top.
2. **Zero vendor hardcoding**: Kaly maintains **no closed backend enum**, **no `if backend == "<vendor>"` branches**, and **no hand-written `docker` CLI / `local` subprocess fallback tracks**. All OpenSOL backends run through `OpenSolMachineRuntime` driven by `BackendConfig.from_dict()`, `SandboxSpec.from_dict()`, `opensol.list_backends()`, and `.capabilities()`, while `MachineBackend` remains an open registry for custom host plugins.
3. **Gateway & Worker direct connectivity (zero Redis RPC)**: Both `kaly-gateway` (for synchronous Direct Machine APIs) and `kaly-worker` (for Agent Loop tool execution, Idle Stopper, and Stage-2/3 GC) invoke `OpenSolMachineRuntime` directly (or via an optional internal HTTP/gRPC machine proxy in segmented networks — never Redis).

---

## 2. `MachineBackendProfile`, Pooled `AsyncBackend`, and Credential-Free `machine_ref`

Kaly mirrors OpenSOL's separation of access config, creation spec, and credential-free identity via a clean `MachineBackendProfile` (resolved ephemerally in memory via `AdmissionProvider`, never persisted with secrets to PG/Redis; zero `DaemonDialConfig` fields):

```python
@dataclass(frozen=True)
class MachineBackendProfile:
    profile_id: str
    backend: str                              # Open string matching opensol BackendConfig.backend
    ownership_mode: Literal["managed", "attached"] = "managed"
    opensol_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
    default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    opensol_connection_config: Mapping[str, Any] | None = field(default=None, repr=False)
    opensol_process_manager_config: Mapping[str, Any] | None = field(default=None, repr=False)
    local_root: str | None = None
    idle_stop_ttl_seconds: int = 900
    readiness_timeout_seconds: float = 30.0
    max_keep_awake_seconds: int = 3600
```

- **Pooled `AsyncBackend` + `MachineLease`**: Pools `opensol.AsyncBackend` instances keyed by `(profile_id, credential_fingerprint)` and evicts entries immediately on credential rotation or `POST /v3/revocations`.
- **Credential-free `kaly_machines.machine_ref` JSON**:
  ```json
  {
    "v": 1,
    "profile_id": "e2b-code",
    "sandbox_ref": { "backend": "e2b", "id": "sbx_019abc..." },
    "local_layout": null,
    "connection_endpoint": null
  }
  ```
  - For `managed` `local` machines (`BackendCapabilities.sandboxes == None`), `sandbox_ref` is `null` and `local_layout` stores validated `(root_dir, home_dir, workspace_dir)` under `profile.local_root`.

---

## 3. Predicate-Driven Lifecycle, Capability Projection, and Idle Stopper

All lifecycle behavior is driven purely by OpenSOL `.capabilities()` predicates:

| Operation | Predicate-Driven OpenSOL Behavior | Error & Idempotency Contract |
| --- | --- | --- |
| **`create_machine`** | 1) **`attached`**: validate config & connection reachability, write `machine_ref`, create no host;<br/>2) **`managed` with `sandboxes`**: build `SandboxSpec.from_dict(...)` with audit labels (`kaly.namespace`, `kaly.rg_id`, `kaly.machine_id`), `create()`, `start()` if stopped, poll `inspect()` until `running` (compensating `delete()` on failure);<br/>3) **`managed` with `local_root`**: allocate `<local_root>/<namespace>/<machine_id>/{home,workspace}` (`0700`);<br/>4) Non-null `source`: dispatch unified `fork` or `snapshot` derivation with fail-closed `ForkFidelity`. | `create()` timeouts reconcile via `labels["kaly.machine_id"]` during Worker GC. |
| **`acquire`** | 1) **`managed` with `sandbox_ref`**: `inspect()` -> `NotFoundError`/`failed`/`completed` raises **`MachineLostError`**; `stopped` triggers `start()` + readiness poll (retrying once on `ConflictError` race with Idle Stopper);<br/>2) **`attached`**: bind `AsyncConnection` and validate reachability (failures raise **`MachineUnavailableError`**);<br/>3) Refresh `kaly_machines.last_used_at`, bind `AsyncConnection` (+ optional `AsyncProcessManager`), start in-memory `_keepalive`, return `MachineLease`. | Lazy per-machine acquisition. Transport/auth errors are never misclassified as `MachineLostError`. |
| **`release`** | Cancel in-memory `_keepalive` and release local lease handles (keeping pooled `AsyncBackend` warm). | **Never calls `sandbox.stop()` on `release()`.** |
| **`destroy_machine` / `detach_machine`** | **`managed`**: `delete()` (`NotFoundError` is idempotent success) + confirm `NotFoundError` via bounded `inspect()` polling (or delete `local_layout`); **`attached`**: release local bindings and transition synchronously to `detached` without touching external hosts. | Overrides `awake_until`. |
| **`fork_machine` / `create_snapshot`** | Dispatches via structured `ForkCapabilities` ([../opensol/README.md](../opensol/README.md) **O6**): native `sandbox.fork(...)` / immutable fork point when supported, or `filesystem_only` archive derivation via OpenSOL `Connection.transfer` where supported; fails closed (`400 unsupported`) when requested fidelity exceeds capability. | Reports honest `actual_fidelity`; zero daemon `reset-ephemeral` dependency. |

### 3.1 Single-Truth Capability Projection & Generalized Worker Idle Stopper

- **`sleep_behavior`**: `stop is None` -> `"never"`; `stop.preserves_memory == true` -> `"hibernate_on_idle"`; `stop.preserves_memory == false` -> `"ephemeral"`.
- **Generalized Worker Idle Stopper**: Scans every active `managed` Machine projecting `sleep_behavior == "ephemeral"` with `last_used_at < now() - idle_stop_ttl AND (awake_until IS NULL OR awake_until < now())` and calls `sandbox.stop()` while leaving logical `status = 'active'`.
- **Layer-1 `keep_awake`**: `hibernate_on_idle` pushes extended deadline via OpenSOL **O1** `Sandbox.set_timeout()`; `ephemeral` sets `kaly_machines.awake_until` to exempt from the Idle Stopper; `never` returns `{"supported": false}`.
- **Forward-compatible parsing**: Never uses `extra="forbid"` on OpenSOL capability structures; unknown fields pass through to `opensol_raw`, missing fields fail closed to `false`/`None`.

---

## 4. Execution, Two-Layer File Transfer, and Optional Layer-3 `ProcessManager`

- **Command execution (`exec`)**: Invokes `AsyncConnection.exec(...)` / `.shell(...)` with `ExecRequest.max_output_bytes` (**O4**). When `ProcessManager` is enabled and cancellable execution is requested, uses `spawn()` + `kill()`/`signal(15)`; otherwise honors `cancellation = "no_target_termination_guarantee"`.
- **Unified 2-layer file transfer ([04-machine-and-sandbox.md](./04-machine-and-sandbox.md) §4)**:
  - Cross-`Machine` transfers, attachments, and large files flow through **`ArtifactStore` SPI** (pre-signed URLs + Worker streaming bridge to OpenSOL `Connection.transfer`);
  - Sandbox single-file / archive operations (`files/{read,write,upload,download}`) route directly through OpenSOL Layer-2 **`Connection.{download,upload}_file` / `{export,import}_archive`** (**O4**), honestly declaring `capabilities.files.supports_list = false` unless natively supported by OpenSOL.
- **Optional Layer-3 `ProcessManager`**: Strictly capability-gated from `AsyncProcessManager.capabilities()`; tracked `ProcessRef`s are scoped to `thread_id` so `force` cancel terminates only that `Thread`'s processes on a shared `Machine`.
