# Kaly Runtime Design 04: `ResourceGroup`, Logical `Machine` Abstraction, Unified `Fork` / `Snapshot`, and Zero-Secrets Transport Boundary

Back to Kaly Overview: [README.md](./README.md) | Core Concepts: [concepts.md](./concepts.md) | Transport, MCP & OAR: [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) | OpenSOL Shared Implementation: [07-machine-opensol-and-transport.md](./07-machine-opensol-and-transport.md) | OpenSOL Upstream Evolution: [../opensol/README.md](../opensol/README.md) | Global Decision Log: [../decisions.md](../decisions.md) (Related: **LD-5 / LD-6 / LD-7 / LD-9 / LD-12 / LD-13**)

---

## 1. Resource Model: `ResourceGroup` + Logical `Machine` + Pure Logical `Snapshot` (LD-7)

Many runtime systems attempt to detach a mutable working directory from its compute instance + `$HOME` and hot-plug it independently across distinct VMs. In real sandbox backends, however:
- **Self-contained VM/container backends** (Docker, E2B, OpenShell, Kubernetes `agent-sandbox`, and managed cloud VMs) bind filesystem and compute into a single isolated instance and cannot cleanly detach or share mutable volumes across arbitrary independent VMs;
- **Pre-existing external hosts** (SSH hosts, standalone `envd`/`sandboxd` endpoints) have no sandbox lifecycle APIs and must never be forced into create/destroy semantics;
- Meanwhile, real-world workloads genuinely require **multiple agents collaborating inside the same physical sandbox** (e.g., main agent + subagent coding and running tests in the same repository) as well as **a single `Thread` mounting multiple execution environments** (e.g., a standard app machine + a GPU machine, or an ephemeral working machine + a long-lived persistent machine).

Kaly avoids false volume-hotplug abstractions and establishes a backend-homogeneous, capability-driven resource model aligned with `packages/opensol` and [concepts.md](./concepts.md) §2–3:

| Entity | Definition & Role | Typical Backend Mapping |
| --- | --- | --- |
| **`ResourceGroup`** | **Purely logical, flat lifecycle and risk-control group** (analogous to a Kubernetes Namespace or Linux process group, with no parent-child hierarchy between groups): bundles 1..N `Thread`s, 0..N owned `Machine`s, and `Channel`s belonging to the same host unit into a single fate-sharing reclamation boundary, and holds `auto_wake_paused` plus optional `auto_wake_credits` | Exists solely in Kaly PostgreSQL (corresponds to no physical disk directory) |
| **`Machine`** | **Logical execution and tool space** strictly owned by a **single owner `ResourceGroup`** with immutable **`ownership_mode: managed \| attached`** and 4 honest states (**`active \| retired \| destroyed \| detached`**); **operable independently of any `Thread` via Direct APIs**, with an **M:N mount relationship** to any same-`namespace` `Thread` (`namespace` is Kaly's sole isolation boundary; zero `allow_cross_group_mount` flags) | - **`managed`**: isolated container / microVM / sandbox CR (e.g., Docker, E2B, OpenShell, Kubernetes `agent-sandbox`) or Kaly-managed local directory pair `(home_dir, workspace_dir)`;<br/>- **`attached`**: pre-existing external host/endpoint (e.g., SSH, standalone `envd`/`sandboxd`, or an explicitly attached external container) |
| **`Snapshot`** | **Pure logical immutable fork point** derived from a `Machine` (`Machine -> Snapshot -> 0..N Machine`), decoupled from the source `Machine`'s lifetime and reusable 1:N to derive new `Machine`s (scoped to `namespace`) | Conceptually **implementation-agnostic**; backed honestly by whatever native immutable-point or fallback mechanism the runtime supports, declared via `ForkFidelity` (`memory_and_fs \| filesystem_only \| none`) |

---

## 2. Logical `Machine` Lifecycle, `ownership_mode`, Physical Liveness, and Unified Derivation

### 2.1 Ownership Mode Separation (`managed` vs. `attached`) and Honest Four States

Aligned 1:1 with OpenSOL `BackendCapabilities.sandboxes`, every `kaly_machines` row carries an immutable **`ownership_mode: "managed" | "attached"`** and honest four-state **`status: "active" | "retired" | "destroyed" | "detached"`**:

| Dimension | `ownership_mode = "managed"` | `ownership_mode = "attached"` |
| --- | --- | --- |
| **OpenSOL Capability Alignment** | `BackendCapabilities.sandboxes != None` (e.g., `docker`, `e2b`, `openshell`, `agent-sandbox`) or Kaly-managed isolated `local` directory pair | `BackendCapabilities.sandboxes == None` (e.g., `ssh`, standalone `envd`/`sandboxd`) or explicit attachment to a pre-existing external host/container |
| **State Transitions** | `active -> retired -> destroyed` (Worker GC asynchronously deletes the physical sandbox and confirms `NotFound`) | `active -> detached` (`retire` synchronously detaches all mounts and releases handles; **never destroys the external host**) |
| **Creation Semantics** | Calls `SandboxManager.create(spec)` (or allocates an isolated `(home_dir, workspace_dir)` for `local`), polls readiness, and compensates with `delete()` on failure | Validates profile configuration and reachability, writes a credential-free `machine_ref`, and creates no physical host |
| **Dormancy & `keep_awake`** | Projects `sleep_behavior` (`hibernate_on_idle \| ephemeral \| never`) from `SandboxCapabilities.stop`; sleeping backends support bounded Layer-1 `keep_awake` | Fixed `sleep_behavior = "never"`, `supports_keep_awake = false` |
| **Failure Mapping** | `NotFoundError` / `failed` / `completed` -> **`MachineLostError`** | Network/auth failure -> **`MachineUnavailableError`** (never misreported as destroyed) |

Kaly's backend contract is completely homogeneous across open backend names (`backend_type: TEXT`) and uses a single structured creation `source`:

```text
MachineRuntime / MachineBackend (open backend registry; built-in generic OpenSolMachineRuntime):
  - create_machine(namespace, resource_group_id, machine_id, source: MachineSource, ...) -> machine_ref: str
  - acquire(machine_ref: str) -> MachineLease    # Transparently wakes sleeping managed instances & starts in-memory keepalive
  - release(lease: MachineLease) -> None         # Stops only this caller's keepalive & local handles; never forces hard stop
  - destroy_machine(machine_ref: str) -> None    # Managed only: unconditionally & idempotently destroys physical sandbox (retire / tombstone)
  - detach_machine(machine_ref: str) -> None     # Attached only: releases local handles/bindings without touching external host
  - fork_machine(source_ref, target_machine_id, fidelity) -> (machine_ref, actual_fidelity)
  - create_snapshot(source_ref, snapshot_id, fidelity) -> (snapshot_ref, actual_fidelity)
  - delete_snapshot(snapshot_ref) -> None
```

### 2.2 Transparent Physical Liveness, Unified `sleep_behavior`, and Dormancy Patterns

Kaly maintains that **a `Machine` always appears to upper layers (`Thread`, Direct API, host) as a purely logical entity whose lifespan strictly follows its owner `ResourceGroup` or explicit single-machine `retire` (with no automatic cold eviction). Underlying physical hot/sleeping transitions are 100% transparent to callers**.

- **No `pause`/`resume` control APIs exposed, and no distributed Machine lease refcount table maintained**:
  - Any access calls `acquire(machine_ref)`, transparently waking a sleeping `managed` instance and updating `kaly_machines.last_used_at`;
  - While holding a `MachineLease`, the Worker runs a periodic in-memory keepalive to refresh the backend's inactivity timeout (or `last_used_at`);
  - `release(lease)` stops only this caller's keepalive and closes local handles/tunnels — **never calling `sandbox.stop()` on `release()`**;
  - Once all concurrent callers release (or a Worker crashes), physical sleep is governed by the backend's inactivity TTL or the Generalized Worker Idle Stopper while logical `status` remains `active`;
  - Unilateral external cloud reclamation on a `managed` Machine raises **`MachineLostError`** (never silently fabricating a blank machine); transient reachability/auth errors on `attached` Machines raise **`MachineUnavailableError`**.

`sleep_behavior` is projected directly from OpenSOL `SandboxCapabilities.stop` (zero hand-maintained static tables):

| OpenSOL `capabilities.sandbox.stop` | Unified `sleep_behavior` | `supports_keep_awake` | Physical Liveness & Dormancy Mechanism |
| --- | --- | --- | --- |
| `None` (including all `attached`) | **`never`** | `false` | Always-on / non-sleeping; `keep_awake` honestly returns `supported: false` |
| `{"preserves_memory": true}` | **`hibernate_on_idle`** | `true` | Native memory-preserving hibernation (e.g., E2B `auto_pause`); `keep_awake` calls native `set_timeout` ([../opensol/README.md](../opensol/README.md) **O1**) |
| `{"preserves_memory": false}` | **`ephemeral`** | `true` | Generalized Worker Idle Stopper scans `status = 'active' AND last_used_at < now() - idle_stop_ttl AND (awake_until IS NULL OR awake_until < now())` and invokes `sandbox.stop()` while leaving logical `status = 'active'` (`keep_awake` exempts from stopping until `awake_until`) |

### 2.3 Optional Bounded `keep_awake` (Layer 1 Physical Liveness) and Static `MachineCapabilities`

**Strict Layer-1 orthogonality**: `keep_awake` controls **Layer-1 physical sandbox liveness / dormancy** (preventing idle sleep/stop until `kaly_machines.awake_until`), and is **strictly orthogonal to Layer-3 `ProcessManager`**. A sandbox does not need Layer-3 `ProcessManager` enabled to support `keep_awake`.

- **Invocation surface**: Optional creation/fork/exec parameter (`keep_awake_seconds`), standalone endpoint `POST /v3/machines/{machine_id}/keep-awake`, and Agent tool `machine_keep_awake(duration_seconds, machine?)` (`0` cancels early; unsupported backends return `supported: false`).
- **Mandatory guardrails**: Enforces `max_keep_awake_seconds` cap (e.g., default `1800–3600s`) and namespace quotas; single-machine or group `retire` immediately overrides `awake_until`.

While hiding `start`/`stop` and exposing **no synchronous real-time physical online-state query**, Kaly projects immutable static **`MachineCapabilities`** directly from OpenSOL `.capabilities()` and (when Tier-2 daemon is enabled) `GET /v1/capabilities` on `GET /v3/machines/{machine_id}` and create/fork responses:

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
    "supports_list": true,
    "via": "machine_daemon"
  },
  "processes": {
    "enabled": false
  },
  "daemon": {
    "enabled": true,
    "supports_reverse_tunnel": true,
    "supports_oar": true
  },
  "opensol_raw": {}
}
```

When parsing OpenSOL capability trees, Kaly **never uses `extra="forbid"`**: fields introduced by newer `opensol` versions flow transparently into `opensol_raw`, while fields absent in older versions fail closed to `false`/`None`.

### 2.4 Unified `Fork` Model, Pure Logical `Snapshot`, and Derivation Hygiene (LD-9 / LD-12)

#### 1) Implementation-Agnostic Logical Derivation Graph

Kaly models **live `Fork`** and **`Snapshot`** as two forms of one unified logical derivation system without coupling the conceptual model to any specific filesystem packaging or CoW mechanism:

- **Live `Fork` (`Machine A -> Machine B`)**: Directly derives a new mutable `Machine B` from mutable `Machine A` (`parent_machine_id = A`).
- **Logical `Snapshot` (`Machine A -> Snapshot S -> 0..N Machine`)**: An **immutable logical fork point** derived from `Machine A`, decoupled from `Machine A`'s lifetime and reusable 1:N to derive new `Machine`s (`base_snapshot_id = S`) as template baselines or rollback checkpoints.

```text
Unified Logical Derivation Graph (Implementation-Agnostic):
  Machine A ──[fork]──────────────────────> Machine B (mutable, parent_machine_id = A)
  Machine A ──[snapshot (immutable point)]─> Snapshot S (immutable logical point, decoupled from A)
                                               └──[create / fork]──> Machine C, D, ... (base_snapshot_id = S)
```

Whether a given backend realizes `Fork` / `Snapshot` via native cloud sandbox cloning/templates or degrades to CoW / filesystem packaging on backends lacking native primitives is strictly a backend-internal detail outside Kaly's conceptual definition.

#### 2) Honest `ForkFidelity` Contract

Both `POST /v3/machines/{machine_id}/fork` and `POST /v3/machines/{machine_id}/snapshots` share the same honest **`ForkFidelity`** contract:

| `ForkFidelity` | Logical State Preserved | Explicitly Not Preserved |
| --- | --- | --- |
| **`memory_and_fs`** | Full running memory, processes, and disk state (backends with native full-state derivation) | Worker in-memory credentials and revoked prior `TransportTunnel`s |
| **`filesystem_only`** | Workspace disk state only (no memory or running processes) | Memory state, running processes, OAR private session dirs, and tunnel tokens |
| **`none`** | Derivation unsupported (e.g., `attached` external hosts) | Fails closed with `400 unsupported` |

- Both endpoints accept optional `fidelity: "auto" | "memory_and_fs" | "filesystem_only"` (default `"auto"`):
  - `"auto"` selects the backend's best supported fidelity and explicitly reports **`actual_fidelity`** in the response;
  - Requesting a fidelity unsupported by the backend **fails closed with `400 unsupported`** — never silently downgrading.

#### 3) Unified Creation Source, Config Evolution, and Derivation Hygiene Guardrails

- **Unified `source` field on creation**: `CreateMachineRequest` uses a single structured `source` field:
  ```python
  MachineSource = (
      {"kind": "machine", "machine_id": str, "fidelity": "auto" | "memory_and_fs" | "filesystem_only"}
      | {"kind": "snapshot", "snapshot_id": str}
      | None  # Clean initial environment
  )
  ```
- **Non-cascading provenance**: `kaly_machines` records factual provenance `parent_machine_id: str | None` and `base_snapshot_id: str | None` (non-cascading; destroying a source `Machine` or deleting a `Snapshot` never breaks derived `Machine`s).
- **Routine config publishes never recreate active `Machine`s**: Rotating a `Machine` to a newer `Snapshot` is always an explicit host decision (`retire` old + `create` with `source={"kind": "snapshot", "snapshot_id": ...}` + update mounts).
- **Full-state derivation hygiene guardrails**:
  1. Before executing a `memory_and_fs` `fork` or `Snapshot`, Worker checks daemon active state (`GET /v1/state`): if an active OAR Turn holds a `TransportTunnel`, the request fails closed with **`409 machine_busy`** by default;
  2. When Worker first takes over a `memory_and_fs`-derived child `Machine` with a Tier-2 daemon, it immediately invokes **`POST /v1/reset-ephemeral`** ([07-machine-opensol-and-transport.md](./07-machine-opensol-and-transport.md) §3.2) to revoke cloned tunnel tokens, terminate any cloned OAR child process groups, and purge inherited `<OARSessionsRoot>/*` directories so the child never inherits another `Thread`'s `machine_local` Checkpoint;
  3. Any `filesystem_only` derivation strictly excludes OAR per-`Thread` session directories and `<runtime_dir>/tunnels/*`;
  4. When a `Machine` is retired, detached, replaced, or lost (`MachineLostError`), affected `Thread`s receive explicit state notification (and any invalidated `machine_local` OAR Checkpoint rebuilds cleanly via Best-Effort Trajectory Rebuild, [02-agent-loop.md](./02-agent-loop.md) §2.3).

---

## 3. `Thread <-> Machine` M:N Mounting, Stable Tools, and Prompt State Injection

`kaly_thread_machines(thread_id, machine_id, alias, is_default, is_execution_host, permissions: rw | ro, mounted_at)` covers all topologies (`0`, `1:1`, `1:N`, `N:1`, and `M:N`) with a single join table (`is_execution_host` designates the sole `rw` host machine for `machine_local` OAR harnesses; see [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §3.4).

### 3.1 Stable Tool Definitions, Prompt State Delta Injection, and Lazy Per-Machine `acquire`

1. **Declarative capability tool catalog — frozen `tools` JSON Schema per session (Prompt Cache preservation)**:
   - Kaly maps OpenSOL capability facets declaratively into canonical tool families (shared across Worker-hosted `pydantic-ai` loops and OAR `/mcp/runtime`):
     - **Execution (OpenSOL Layer 2)**: `machine_exec` (`remote_machine_exec`);
     - **Workspace files (`kapy daemon` `/v1/files/*` or OpenSOL `Connection.transfer`)**: `machine_files_{list,read,write}`;
     - **Layer-1 liveness & derivation (OpenSOL Layer 1)**: `machine_keep_awake`, `machine_fork`, `machine_snapshot`;
     - **Background processes & terminals (OpenSOL Layer 3, registered per capability facet)**: `machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}`, `machine_terminal_{screen,tail}`.
   - For an active `Thread` / `Checkpoint` session, once the initial `tools` definitions (determined by `runtime_config.tool_policies` and enabled capability families) are established, **the `tools` JSON Schema sent to the LLM remains frozen and stable** — Kaly **does not** dynamically add/remove tool definitions or rewrite parameter `enum`s when mounts are added/removed, permissions toggle between `rw` and `ro`, or a `Machine` is retired/detached/lost. This preserves byte-stable `system + tools` prefixes for Anthropic/OpenAI/Gemini **KV Prompt Cache** hit rates and prevents historical tool calls from referencing vanished tools.
2. **Runtime mount & capability changes -> `<machine_state_update>` Prompt delta injection**:
   - Each `Thread` records **`last_machine_state_digest`** (a canonical digest of all mounted `(machine_id, alias, is_default, permissions, ownership_mode, status, capabilities)`) in Checkpoint metadata.
   - On the **first mounted turn** or whenever the digest changes (mount/unmount, `rw`/`ro` change, `retire`/`detached`/`lost`, newly forked machine mounted), Kaly appends a concise structured state update block to the current turn input without mutating the system prompt prefix or `tools` JSON:
     ```xml
     <machine_state_update reason="mount_changed">
     Current mounted machines:
     - alias="dev" (default, rw, managed): sleep=hibernate_on_idle, keep_awake(max=3600s), fork=memory_and_fs, snapshot=memory_and_fs, exec(stdin=true), files=rw, processes=disabled
     - alias="docs" (ro, attached): sleep=never, keep_awake=unsupported, fork=none, snapshot=none, exec(stdin=true), files=ro, processes=disabled
     Removed since last turn:
     - alias="tmp-gpu" (retired)
     </machine_state_update>
     ```
   - **Zero tokens injected when unchanged.**
   - **Fail-closed runtime enforcement**: Even if the LLM ignores the state update and calls an unsupported operation or writes to an `ro` mount, the runtime strictly validates `machine.capabilities ∩ mount.permissions ∩ tool_policies` and returns a clear machine-readable error (e.g., `capability_unsupported: fork(memory_and_fs) is not supported on alias="docs" (fork_fidelity=none)`).
   - **Ergonomic addressing**: Tools omit `machine` to target the `is_default = true` mount (defaulting to the single mount when only 1 exists) or pass `machine="<alias>"` for multi-machine mounts; 0-mount auto-provisioning (when enabled in config) lazily creates 1 same-group `managed` `Machine` (`alias = "default"`, `is_default = true`) on first demand.
3. **Lazy per-machine `acquire`**:
   - Waking a `Thread` into `running` **never preemptively wakes all mounted `Machine`s**; `acquire(machine_ref)` runs lazily only when a tool actually targets that `Machine`;
   - On turn completion or cancellation, `release(lease)` stops this turn's keepalive and closes local clients/tunnels without forcing physical stop.

### 3.2 Security and Concurrency Boundaries for Multiple `Thread`s Sharing One `Machine`

1. **Single-owner lifecycle ownership and `namespace` isolation boundary**:
   - **Unique owner `ResourceGroup`**: Every `Machine` belongs to strictly one owner `kaly_machines.resource_group_id`. Retiring a borrowing `ResourceGroup` only detaches mounts (`DELETE FROM kaly_thread_machines`) and **never destroys or detaches** the external owner's `Machine`. Retiring the owner `ResourceGroup` or the individual `Machine` destroys (`managed`) or detaches (`attached`) the `Machine` and forcefully detaches all mounts pointing to it (including cross-group borrowers);
   - **Sole isolation boundary (`namespace`)**: `ResourceGroup` governs fate-sharing reclamation only (zero `allow_cross_group_mount` column or same-group permission gates). Any active `Thread` may mount or fork any active `Machine` within the **same `namespace`** (`thread.namespace == machine.namespace`, `rw | ro`) via the Host Control Plane, while cross-`namespace` operations fail closed with `403 cross_namespace_forbidden`. Policy-gated Agent runtime `Machine` tools (`POLICY_GATED_RUNTIME_TOOLS`: `create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `machine_fork`, `machine_snapshot`) are **denied by default** via `ToolPolicy`; when explicitly allowed in `runtime_config.tool_policies`, they likewise enforce `ctx.namespace` as the sole isolation boundary (so same-`namespace` cross-`ResourceGroup` machines may be attached, detached, retired, forked, or snapshotted), while any newly created or derived `Machine` / `Snapshot` is always owned by `ctx.resource_group_id`;
   - **Billing attribution**: `Machine` usage reported via `TelemetrySink` is attributed to the `Machine`'s owner `ResourceGroup` and `namespace`.
2. **Shared-container trust domain and command/tunnel isolation**:
   - Every `(thread, machine)` execution allocates an isolated `TransportTunnel` (`tunnel_id` + 256-bit `tunnel_token` written `0600` to `<runtime_dir>/tunnels/<tunnel_id>/token`, indexed only by SHA-256 hash) and an isolated Unix process group (`Setpgid`) / OAR runner session ([06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §1, §3.4): `force`-cancelling `Thread` A terminates only `Thread` A's process group and deletes its `tunnel_id`, **never interfering with `Thread` B on the same `Machine`**;
   - Processes inside the same OS container/UID share OS-level visibility; sharing one `Machine` is appropriate only for **same-trust-domain collaboration**. Agents requiring strong privilege isolation must mount separate `Machine`s.
3. **Environment consistency**:
   - A single `Machine` shares one OS image and `/workspace`. Incompatible toolchains should run on separate `Machine`s and exchange files via §4.
4. **Concurrent read/write control**:
   - Mounts support `permissions = "ro"` (enforced fail-closed by the tool layer, daemon `files_mode = "ro"`, and read-only policies);
   - `kaly_machines.access_mode` supports `concurrent` (default) and `exclusive_shell` (serializing shell execution on the same `Machine`).

---

## 4. Layered File Transfer: `ArtifactStore` Bus × OpenSOL `Connection.transfer` × Machine Daemon File Surface

File movement across Kaly is cleanly split into **object bus** vs. **sandbox last-mile transport** (complementary layers, not competing replacements):

| Scenario | Primary Carrier | Last-Mile Pathway (Capability-Routed) |
| --- | --- | --- |
| **Cross-`Machine` file transfer / Agent attachments / large files** | **`ArtifactStore` SPI** ([05-interfaces.md](./05-interfaces.md) §3) carrying immutable `artifact://` references & metadata (`uri`, `name`, `mime`, `size`; never binary blobs in PG/Redis) | 1. **Preferred (large files / Tier-2 daemon or direct storage egress)**: Direct pre-signed URLs from inside the sandbox, or unbuffered streaming via `kapy daemon` Reverse-H2 `/artifacts/*` (zero Worker memory buffering);<br/>2. **Pure OpenSOL air-gapped / daemonless sandbox**: Worker streams directly between **OpenSOL `Connection.{download,upload}_file` / `{export,import}_archive`** ([../opensol/README.md](../opensol/README.md) **O4**) and `ArtifactStore` |
| **Interactive workspace browsing & editing (`files/{list,read,write,upload,download}`)** | Live workspace operation (does not persist to `ArtifactStore`) | 1. **Tier-2 daemon (`packages/kaly-machine/files`) enabled**: Uses `/v1/files/*` (full `list`, bounded `offset`/`limit` preview, `write`/`upload`/`download`, and `os.Root` symlink-escape protection);<br/>2. **No Tier-2 daemon**: If OpenSOL `Connection` declares `transfer.file`, provides capability-gated single-file read/write/upload/download and honestly declares `capabilities.files.supports_list = false` |

---

## 5. Standalone Reverse-H2 Transport (`TransportTunnel`) and Zero-Secrets-at-Rest Memory Model (LD-5 / LD-6 / LD-13)

1. **Dedicated pure Reverse-H2 transport**: Kaly isolates all Machine-to-Worker reverse communication into a standalone, host-agnostic **`Machine Reverse-H2 Transport`** layer (`TransportTunnel`, strictly scoped to transport, local proxying, optional streaming files, and optional OAR control; full wire protocol, loopback TCP/UDS listeners, MCP-over-Tunnel, and OAR integration are detailed in [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) §1–2). The lease-holding `kaly-worker` lazily dials an isolated `tunnel_id` per `(thread, machine)` to serve `/llm/*`, `/mcp/*`, `/artifacts/*`, and optional host-mounted `/host/*` routes inside the `Machine`; **Workers never expose any inbound listening ports**.
2. **Zero secrets at rest**: Kaly PostgreSQL and Redis strictly prohibit persisting any plaintext tokens, API keys, or signing keys.
3. **Wake admission exchanges for short-lived in-memory credentials**: Before a Worker claims an `idle` / `interrupted` `Thread` to start a turn (or renews a long-running turn, `purpose: "wake" | "renew"`), it must invoke the `AdmissionProvider` SPI ([05-interfaces.md](./05-interfaces.md) §3) to obtain short-lived runtime credentials with a 15–30 minute TTL. These reside exclusively in Worker process memory inside `TunnelContext` and are never written to `Machine` environment variables or disk; processes inside the `Machine` see only the ephemeral local `tunnel_token` bound to their `TransportTunnel`.
4. **Permanent denial vs. transient backoff**:
   - `401 / 403 / 404` (revocation, invalid credentials, archived agent, tombstone): writes an `admission_denied(reason)` fact, marks pending `kaly_switchboard_inbox` rows as `dropped(reason="admission_denied")` (recording `input_dropped`), clears `has_pending_work`, and releases the lease — **never retrying infinitely**;
   - `5xx` or timeout: schedules retries using bounded exponential backoff via `kaly_threads.next_wake_at`.
5. **Proactive renewal for long turns and dual-layer revocation**: Before a single turn approaches the credential TTL (e.g., 15 minutes), the Worker proactively renews and re-verifies permissions via `AdmissionProvider`, immediately issuing a `force` cancel and tearing down the `TransportTunnel` if renewal is denied. Simultaneously, `POST /v3/revocations` nudges the lease-holding Worker to re-verify/abort immediately (and evicts pooled `AsyncBackend` handles bound to revoked credentials), reinforced by real-time host-side authorization on every outbound call.
