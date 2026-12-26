# Kaly Runtime Design 04: `ResourceGroup`, Logical `Machine`, Unified `Fork` / `Snapshot`, and Zero-Secrets Boundary

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · OpenSOL Runtime Implementation: [06-opensol-machine-runtime.md](./06-opensol-machine-runtime.md) · OpenSOL Upstream Design: [../opensol/README.md](../opensol/README.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-5 / LD-6 / LD-7 / LD-9 / LD-12**)

---

## 1. Resource Model: `ResourceGroup` + Logical `Machine` + Pure Logical `Snapshot` (LD-7)

Real sandbox backends (Docker, E2B, OpenShell, Kubernetes `agent-sandbox`) bind filesystem and compute into self-contained instances, while pre-existing external hosts (SSH, standalone `envd`/`sandboxd`) have no sandbox lifecycle APIs. Kaly avoids leaky cross-VM detachable volume abstractions and defines a homogeneous, capability-driven resource model directly over Tier-1 `packages/opensol`:

| Entity | Definition & Role | Typical OpenSOL Mapping |
| --- | --- | --- |
| **`ResourceGroup`** | **Purely flat lifecycle fate-sharing container** (no hierarchy, no anti-loop credits): bundles `0..N Thread` and `0..N Machine` belonging to one host lifecycle unit into a single synchronous retirement boundary | Exists solely in Kaly PostgreSQL |
| **`Machine`** | **Logical execution and tool space** owned by a **single owner `ResourceGroup`** with immutable **`ownership_mode: managed \| attached`** and 4 honest states (**`active \| retired \| destroyed \| detached`**); operable independently via Direct Machine APIs and **M:N mounted** onto any same-`namespace` `Thread` | - **`managed`**: isolated container / microVM / K8s sandbox (`docker`, `e2b`, `openshell`, `agent-sandbox`) or Kaly-managed local directory pair `(home_dir, workspace_dir)`;<br/>- **`attached`**: pre-existing external host/endpoint (`ssh`, standalone `envd`/`sandboxd`) |
| **`Snapshot`** | **Pure logical immutable fork point** (`Machine -> Snapshot -> 0..N Machine`), decoupled from source `Machine` lifetime and reusable 1:N within `namespace` | Implementation-agnostic at the conceptual layer; backed honestly by OpenSOL capabilities declared via `ForkFidelity` |

---

## 2. Logical `Machine` Lifecycle, Physical Liveness, `keep_awake`, and Unified Derivation

### 2.1 `ownership_mode` (`managed` vs. `attached`) and Honest Four States

Aligned 1:1 with OpenSOL `BackendCapabilities.sandboxes`:

| Dimension | `ownership_mode = "managed"` | `ownership_mode = "attached"` |
| --- | --- | --- |
| **OpenSOL Alignment** | `BackendCapabilities.sandboxes != None` (or Kaly-managed isolated `local` directory pair) | `BackendCapabilities.sandboxes == None` (e.g., `ssh`, standalone `envd`/`sandboxd`) or explicitly attached external container |
| **State Transitions** | `active -> retired -> destroyed` (Worker GC asynchronously deletes physical sandbox and confirms `NotFound`) | `active -> detached` (`retire` synchronously detaches mounts and releases handles; **never destroys the external host**) |
| **Dormancy & `keep_awake`** | Projects `sleep_behavior` (`hibernate_on_idle \| ephemeral \| never`) from `SandboxCapabilities.stop`; sleeping backends support bounded Layer-1 `keep_awake` | Fixed `sleep_behavior = "never"`, `supports_keep_awake = false` |
| **Failure Mapping** | `NotFoundError` / `failed` / `completed` -> **`MachineLostError`** | Network/auth failure -> **`MachineUnavailableError`** |

### 2.2 Transparent Physical Liveness, Unified `sleep_behavior`, and Layer-1 `keep_awake`

A `Machine` always presents as a purely logical entity whose lifespan follows its owner `ResourceGroup` or explicit single-machine `retire`. Underlying physical hot/sleeping transitions remain 100% transparent (no `pause`/`resume` APIs and no synchronous live power-state query):
- Any operation calls `acquire(machine_ref)`, transparently waking sleeping `managed` instances, refreshing `kaly_machines.last_used_at`, and maintaining an in-memory keepalive for the lease duration;
- `release(lease)` stops only this caller's keepalive and local handles — **never calling `sandbox.stop()` on `release()`**;
- `sleep_behavior` is projected directly from OpenSOL `SandboxCapabilities.stop`:
  - `None` (including all `attached`) -> **`never`** (`supports_keep_awake = false`);
  - `{"preserves_memory": true}` -> **`hibernate_on_idle`** (`supports_keep_awake = true`; native hibernation + OpenSOL **O1** `set_timeout`);
  - `{"preserves_memory": false}` -> **`ephemeral`** (`supports_keep_awake = true`; Generalized Worker Idle Stopper calls `sandbox.stop()` after `idle_stop_ttl` when `awake_until IS NULL OR awake_until < now()`, preserving logical `status = 'active'`).
- **Bounded Layer-1 `keep_awake`** (strictly orthogonal to Layer-3 `ProcessManager`): Exposed via optional creation/fork/exec `keep_awake_seconds`, `POST /v3/machines/{id}/keep-awake`, and Agent tool `machine_keep_awake(duration_seconds, machine?)`, capped by `max_keep_awake_seconds` (`0` cancels early; `retire` overrides immediately).

Static **`MachineCapabilities`** (projected solely from OpenSOL `.capabilities()`, forward-compatible with `opensol_raw`, never `extra="forbid"`):

```json
{
  "ownership_mode": "managed",
  "sleep_behavior": "hibernate_on_idle",
  "supports_keep_awake": true,
  "default_idle_sleep_seconds": 300,
  "max_keep_awake_seconds": 3600,
  "fork_fidelity": "memory_and_fs",
  "snapshot_fidelity": "memory_and_fs",
  "exec": {
    "supports_stdin": true,
    "cancellation": "no_target_termination_guarantee"
  },
  "files": {
    "enabled": true,
    "mode": "rw",
    "supports_list": false,
    "supports_file": true,
    "supports_archive": true,
    "via": "opensol_transfer"
  },
  "processes": {
    "enabled": false
  },
  "opensol_raw": {}
}
```

### 2.3 Unified `Fork` Model and Pure Logical `Snapshot`

Kaly models **live `Fork`** (`Machine A -> Machine B`, `parent_machine_id`) and pure logical immutable **`Snapshot`** (`Machine A -> Snapshot S -> 0..N Machine`, `base_snapshot_id`) as one implementation-agnostic logical derivation system with honest **`ForkFidelity`**:

| `ForkFidelity` | Logical State Preserved | Behavior on Request |
| --- | --- | --- |
| **`memory_and_fs`** | Full running memory, processes, and disk state | Supported on backends with native full-state fork/snapshot |
| **`filesystem_only`** | Workspace disk state only (no running memory/processes) | Supported on filesystem/archive derivation backends |
| **`none`** | Derivation unsupported (e.g., `attached` hosts) | Fails closed with `400 unsupported` |

- Both `POST /v3/machines/{id}/fork` and `POST /v3/machines/{id}/snapshots` accept `fidelity: "auto" | "memory_and_fs" | "filesystem_only"` (default `"auto"`), report `actual_fidelity`, and **fail closed with `400 unsupported`** if explicitly requested fidelity exceeds capability.
- `CreateMachineRequest` accepts a single structured `source`:
  ```python
  MachineSource = (
      {"kind": "machine", "machine_id": str, "fidelity": "auto" | "memory_and_fs" | "filesystem_only"}
      | {"kind": "snapshot", "snapshot_id": str}
      | None
  )
  ```
- Provenance (`parent_machine_id`, `base_snapshot_id`) is non-cascading; routine config updates never recreate active `Machine`s.

---

## 3. `Thread <-> Machine` M:N Mounting, Frozen LLM Tools, and `<machine_state_update>` Deltas

`kaly_thread_machines(thread_id, machine_id, alias, is_default, permissions: rw | ro, mounted_at)` supports `0`, `1:1`, `1:N`, `N:1`, and `M:N` topologies freely across any active `Thread` and `Machine` within the same `namespace`.

### 3.1 Frozen LLM `tools` Schema + Prompt State Delta Injection (Retained per D8)

1. **Frozen per-session LLM `tools` JSON Schema (KV Prompt Cache preservation)**:
   - Canonical `Machine` tool families map declaratively from OpenSOL capability facets: `machine_exec`, `machine_files_{read,write}`, `machine_keep_awake`, `machine_fork`, `machine_snapshot`, and (when Layer-3 capability family is enabled) `machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}` / `machine_terminal_{screen,tail}`.
   - Once established for a `Thread` session, the `tools` JSON Schema sent to the LLM stays **frozen** across mounts/unmounts, `rw`/`ro` toggles, and single-machine retirements — preserving byte-stable `system + tools` prefixes for KV Prompt Cache hit rates.
2. **Runtime mount & capability changes -> `<machine_state_update>` Prompt delta**:
   - `kaly_thread_checkpoints` tracks `last_machine_state_digest` (canonical digest of all mounted `(machine_id, alias, is_default, permissions, ownership_mode, status, capabilities)`).
   - On the first mounted turn or whenever the digest changes, Kaly appends a concise `<machine_state_update>` block to the turn input (zero tokens injected when unchanged):
     ```xml
     <machine_state_update reason="mount_changed">
     Current mounted machines:
     - alias="dev" (default, rw, managed): sleep=hibernate_on_idle, keep_awake(max=3600s), fork=memory_and_fs, snapshot=memory_and_fs, exec(stdin=true), files=rw(transfer), processes=disabled
     - alias="docs" (ro, attached): sleep=never, keep_awake=unsupported, fork=none, snapshot=none, exec(stdin=true), files=ro(transfer), processes=disabled
     Removed since last turn:
     - alias="tmp-gpu" (retired)
     </machine_state_update>
     ```
   - **Fail-closed runtime enforcement**: Every tool call validates `machine.capabilities ∩ mount.permissions ∩ tool_policies` at execution time and returns a structured machine-readable error when disallowed.
3. **Lazy per-machine `acquire`**: Waking a `Thread` never preemptively wakes all mounted `Machine`s; `acquire(machine_ref)` runs lazily on first tool access and releases on turn completion/cancellation.

### 3.2 Concurrency and Trust Boundaries on Shared `Machine`s

- **Single-owner lifecycle**: Retiring a borrowing `ResourceGroup` only unmounts borrowed `Machine`s and never destroys or detaches the owner's `Machine`.
- **Same-trust-domain sharing**: Multiple `Thread`s sharing one `Machine` share OS-level container visibility; agents requiring hard privilege isolation must mount separate `Machine`s. Mounts support `permissions = "ro"` (fail-closed) and `kaly_machines.access_mode` supports `concurrent` (default) or `exclusive_shell`.

---

## 4. Unified Two-Layer File Transfer (D8)

File movement is unified cleanly onto **two complementary layers** (removing the 3rd Go guest daemon file track):

| Scenario | Primary Layer | Mechanism & Guarantees |
| --- | --- | --- |
| **Cross-`Machine` transfers, attachments, and large files** | **`ArtifactStore` SPI** (`artifact://<uuidv7>`) | Immutable object bus (S3/MinIO or LocalFS) with short-lived pre-signed upload/download URLs, size/SHA-256 verification, and Stage-3 `purge_scope` cleanup. Binary blobs never enter PostgreSQL or Redis. |
| **Sandbox last-mile file & archive I/O (`files/{read,write,upload,download}`)** | **OpenSOL Layer-2 `Connection.transfer`** ([../opensol/README.md](../opensol/README.md) **O4**) | Direct capability-gated streaming (`download_file`, `upload_file`, `export_archive`, `import_archive`) between callers/`ArtifactStore` and the sandbox. Backends without native transfer honestly declare `files.enabled = false` (`400 unsupported`); `capabilities.files.supports_list` honestly reflects OpenSOL capability (`false` unless natively supported; agents/callers list directories via `exec` when needed). |

---

## 5. Zero-Secrets-at-Rest Memory Model & Wake Admission (LD-6)

1. **Zero secrets at rest**: Kaly PostgreSQL and Redis never persist plaintext tokens, model API keys, MCP credentials, or webhook signing secrets.
2. **Wake & renewal admission (`purpose: "wake" | "renew"`)**: Before every turn and proactively before credential TTL expiry (~15m) on long turns, `kaly-worker` calls `AdmissionProvider` to obtain `config_hash`, `runtime_config`, and short-lived credentials held exclusively in Worker process memory (consumed in-process by `ModelGateway`, `OpenSolMachineRuntime`, and direct Worker-side MCP clients — never written to `Machine` disk or env).
3. **Permanent denial vs. transient backoff**:
   - `401 / 403 / 404`: Records `admission_denied(reason)`, marks pending `kaly_switchboard_inbox` items `dropped(reason="admission_denied")`, clears `has_pending_work`, emits terminal callback, and releases the lease;
   - `5xx` / timeout: Retries with bounded exponential backoff via `kaly_threads.next_wake_at`.
4. **Push revocation**: `POST /v3/revocations` nudges lease-holding Workers to abort/re-verify affected active Threads, evicts pooled OpenSOL `AsyncBackend` handles bound to revoked scopes, and terminates matching live SSE streams with `event: error (code="revoked")`.
