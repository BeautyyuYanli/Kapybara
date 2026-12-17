# VoltAgent Runtime Design 07: Generic OpenSOL Runtime (`OpenSolMachineRuntime`) and Guest Library (`packages/voltagent-machine`)

Back to VoltAgent Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Machine Abstraction: [04-machine-and-stub.md](./04-machine-and-stub.md) · Transport, MCP & OAR: [06-transport-mcp-and-oar.md](./06-transport-mcp-and-oar.md) · OpenSOL Upstream Design: [../opensol/README.md](../opensol/README.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-2 / LD-3 / LD-5 / LD-6 / LD-7 / LD-9 / LD-12 / LD-13**)

> **Shared Scope**: This document specifies the **host-agnostic runtime implementations** built directly into VoltAgent and **shared by all hosts**: the single generic **`OpenSolMachineRuntime`** over `packages/opensol` (zero vendor hardcoding, zero legacy fallback tracks) and the reusable Go Machine library **`packages/voltagent-machine`** (embedded into host-branded Machine executables such as Kapy's `kapy daemon`).
>
> **Deferred Scope (`mcp_gateway`)**: Integrating `packages/mcp_gateway` is **explicitly out of current VoltAgent scope**. Worker-hosted `pydantic-ai` loops connect to configured upstream MCP servers directly via native MCP clients, and Tier-2 `/mcp/ext/*` proxying uses direct per-server forwarding inside `voltagent-worker`. Future adoption of `packages/mcp_gateway` is tracked separately in [../memos/mcp-gateway-persistent-sessions.md](../memos/mcp-gateway-persistent-sessions.md).

---

## 1. Unified Layered Topology and Ownership Boundaries

```mermaid
flowchart TB
    subgraph CP["VoltAgent Server Control Plane (apps/voltagent/server/src/voltagent/machine)"]
        AGG["Logical Machine Aggregate (PG voltagent_machines)<br/>• ownership_mode: managed | attached · 4 honest states<br/>• ResourceGroup ownership & Thread M:N mounting<br/>• Transparent wake / Idle Stopper / Layer-1 keep_awake<br/>• Unified Fork + pure logical Snapshot (ForkFidelity)<br/>• Single-truth static MachineCapabilities projection"]
        LEASE["MachineLease & Pooled AsyncBackend<br/>Reuses opensol.AsyncBackend per (profile_id, credential_fingerprint)"]
        PROMPT["Capability Tool Catalog + Turn Prompt State Projector<br/>Frozen tools schema + <machine_state_update> Prompt deltas"]
        AGG --> LEASE
        AGG --> PROMPT
    end

    subgraph SUB["OpenSOL Infrastructure Primitives (packages/opensol · Rust + PyO3 · Strictly 3 Layers · Zero Control Plane)"]
        L1["Layer 1: SandboxManager / Sandbox<br/>create / inspect / start / stop / delete / fork / [O1] set_timeout / [O2] expose_port"]
        L2["Layer 2: Connection<br/>Short exec / shell ([O4] max_output_bytes) + capability-gated transfer (file / archive stream)"]
        L3["Layer 3: ProcessManager (capability-optional)<br/>Pueue / Tmux / envd · Process / Output / Terminal"]
    end

    subgraph GUEST["Guest Agent Runtime Surface (packages/voltagent-machine · Pure Go Library -> kapy daemon)"]
        CTRL["Control Plane Meta Endpoints (Bearer)<br/>/v1/capabilities · /v1/state · /v1/reset-ephemeral"]
        TUN["Reverse-H2 Tunnel & Local Reverse Proxy<br/>/v1/tunnels/* · /llm/* · /mcp/* · /artifacts/* · /host/*"]
        FS["[Optional] os.Root Interactive Workspace File Surface<br/>/v1/files/* (list / read / write / upload / download)"]
        OAR["[Optional] OAR Runner Control & Process-Group Isolation<br/>/v1/oar/sessions/*"]
    end

    LEASE -- "Layer 1/2/3 forward primitives" --> SUB
    LEASE -. "Guest control-plane dial (daemon_dial / O2)" .-> GUEST
```

Four strict boundary rules apply across every host:
1. **Orthogonal responsibilities, zero duplication**: `packages/opensol` is the sole forward infrastructure layer (strictly 3 layers, zero control plane, honest capabilities); VoltAgent Server owns logical governance; `packages/voltagent-machine` (packaged by hosts as e.g. `kapy daemon`) owns guest-side reverse transport, optional interactive `os.Root` workspace browsing, and optional OAR process control.
2. **Zero vendor hardcoding**: VoltAgent Server maintains **no closed backend enum**, **no `if backend == "<vendor>"` branches**, and **no hand-written `docker` CLI / `local` subprocess fallback**. All OpenSOL backends run through a single generic `OpenSolMachineRuntime` driven by polymorphic `from_dict()` + `.capabilities()`, while `MachineBackend` remains an open registry for proprietary host plugins.
3. **Two-tier activation (no forced guest daemon)**:
   - **Tier 1 (OpenSOL-only, zero guest daemon)**: Built-in Worker-hosted `pydantic-ai` loops and Direct Machine APIs (`exec`, capability-gated `transfer` files, `keep-awake`, `fork`/`snapshots`) run directly over `opensol.AsyncSandboxManager` + `opensol.AsyncConnection` (+ optional `AsyncProcessManager`).
   - **Tier 2 (Guest daemon embedding `packages/voltagent-machine`)**: Activated lazily when a `Thread` runs Machine-hosted OAR (`harness.type = "oar"`), requires full interactive `/v1/files/*` (`list` + `os.Root`), or needs Reverse-H2 callback routes (`/llm/*`, `/mcp/*`, `/artifacts/*`, `/host/*`).
4. **Explicit non-goal for `packages/voltagent-machine`**: The guest Go library **never implements `/v1/exec` or `/v1/processes/*`** (and never bundles OS sandbox implementations such as Linux Landlock). All forward command execution and background processes belong exclusively to OpenSOL Layer 2 / Layer 3.

---

## 2. Generic `OpenSolMachineRuntime` (`packages/opensol`)

Reference upstream docs: [../opensol/README.md](../opensol/README.md) · [../../packages/opensol/README.md](../../packages/opensol/README.md) · [../../packages/opensol/bindings/python/README.md](../../packages/opensol/bindings/python/README.md).

### 2.1 Three-Part Orthogonal `MachineBackendProfile`, Pooled `AsyncBackend`, and Credential-Free `machine_ref` (LD-6)

VoltAgent mirrors OpenSOL's separation of access configuration (`BackendConfig`), creation spec (`SandboxSpec`), and credential-free resource identity (`SandboxRef`) via three orthogonal profile segments (resolved ephemerally in Worker memory via `AdmissionProvider`, never persisted to VoltAgent PostgreSQL/Redis):

```python
@dataclass(frozen=True)
class DaemonDialConfig:
    """Guest Go daemon (e.g. kapy daemon) dialing & bootstrap config (orthogonal to OpenSOL)."""
    mode: Literal["none", "local_uds", "direct_http", "opensol_expose", "ssh_forward"] = "none"
    endpoint_template: str | None = None      # e.g. http://{host}:{port} or direct URL
    port: int = 8780
    control_token: str | None = field(default=None, repr=False)
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    files_mode: Literal["rw", "ro"] = "rw"
    daemon_binary: str = "voltagent-machine"
    daemon_args: tuple[str, ...] = ()
    oar_sessions_root: str | None = None
    oar_runner_cmd: str = "voltagent-oar-runner"

@dataclass(frozen=True)
class MachineBackendProfile:
    profile_id: str
    backend: str                              # Open string matching opensol BackendConfig.backend
    ownership_mode: Literal["managed", "attached"] = "managed"
    opensol_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
    default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    opensol_connection_config: Mapping[str, Any] | None = field(default=None, repr=False)
    opensol_process_manager_config: Mapping[str, Any] | None = field(default=None, repr=False)
    daemon_dial: DaemonDialConfig = field(default_factory=DaemonDialConfig)
    local_root: str | None = None
    idle_stop_ttl_seconds: int = 900
    readiness_timeout_seconds: float = 30.0
    max_keep_awake_seconds: int = 3600
```

- **Polymorphic OpenSOL construction**: `OpenSolMachineRuntime` builds OpenSOL objects exclusively via `opensol.BackendConfig.from_dict({"backend": profile.backend, **profile.opensol_config})` and `opensol.SandboxSpec.from_dict(...)` (paired with OpenSOL **O3** `opensol.list_backends()`). Adding a new sandbox implementation to `packages/opensol` requires **zero core code changes** in VoltAgent Server.
- **Pooled `AsyncBackend` + `MachineLease`**: Workers pool `opensol.AsyncBackend` instances keyed by `(profile_id, credential_fingerprint)` (sharing Docker HTTP pools, OpenShell gRPC channels, and E2B `envd` read-only discovery caches). `MachineLease` holds the acquired connection context and in-memory keepalive; pooled entries are immediately evicted on credential rotation or `POST /v3/revocations`.
- **Credential-free `voltagent_machines.machine_ref` JSON**:
  ```json
  {
    "v": 1,
    "profile_id": "e2b-code",
    "sandbox_ref": { "backend": "e2b", "id": "sbx_019abc..." },
    "local_layout": null,
    "connection_endpoint": null
  }
  ```
  - `voltagent_machines.backend_type` is an open `TEXT` column matching `profile.backend`.
  - For `managed` `local` machines (where OpenSOL `BackendCapabilities.sandboxes == None`), `sandbox_ref` is `null` and `local_layout` records validated `(root_dir, home_dir, workspace_dir)` under `profile.local_root`.

### 2.2 Predicate-Driven Lifecycle, `ownership_mode`, and Unified Derivation Mapping

All lifecycle operations in `OpenSolMachineRuntime` are driven purely by OpenSOL `.capabilities()` predicates — never by vendor name comparisons:

| Runtime Operation | Predicate-Driven OpenSOL Behavior | Contracts & Error Semantics |
| --- | --- | --- |
| **`create_machine(...)`** | 1. **If `ownership_mode == "attached"`**: validate config & connection reachability, write credential-free `machine_ref`, create no physical host;<br/>2. **If `ownership_mode == "managed"` and `capabilities.sandboxes` is present**: build `SandboxSpec.from_dict(...)` with audit labels (`voltagent.namespace`, `voltagent.rg_id`, `voltagent.machine_id`), call `sandbox = await manager.create(spec)`; if `inspect().state == "stopped"`, call `await sandbox.start()`; poll `inspect()` within `readiness_timeout_seconds` until `running` (compensating `delete()` on failure or `failed`/`completed`);<br/>3. **If `ownership_mode == "managed"` with `local_root` (`local`)**: atomically allocate `<local_root>/<namespace>/<machine_id>/{home,workspace}` (`0700`);<br/>4. If `source` is `{"kind": "machine", ...}` or `{"kind": "snapshot", ...}`, execute unified derivation with `ForkFidelity` enforcement. | `create()` timeouts reconcile via `labels["voltagent.machine_id"]` during Worker GC. |
| **`acquire(machine_ref)`** | 1. **Managed with `sandbox_ref`**: `sandbox = manager.get(ref)` -> `info = await sandbox.inspect()`:<br/>   - `NotFoundError` or `info.state in {"failed", "completed"}` -> raise **`MachineLostError`** (**LD-7**);<br/>   - `info.state == "stopped"` -> `await sandbox.start()` and poll until `running` (retry once on `ConflictError` race with Idle Stopper);<br/>2. **Attached**: bind `AsyncConnection` and validate reachability (network/auth failures raise **`MachineUnavailableError`**, never `MachineLostError`);<br/>3. Update `voltagent_machines.last_used_at = now()`, bind `AsyncConnection` (+ optional `AsyncProcessManager`), start in-memory `_keepalive`, and return `OpenSolMachineLease`. | Lazy per-machine acquisition ([04-machine-and-stub.md](./04-machine-and-stub.md) §3.1). `PermissionError` / `TransportError` / `TimeoutError` are never misclassified as `MachineLostError`. |
| **`release(lease)`** | Cancel in-memory `_keepalive`, tear down any turn-scoped `TransportTunnel` and output subscriptions, and release local lease handles (keeping pooled `AsyncBackend` warm). | **Never calls `sandbox.stop()` on `release()`** — preserves concurrent multi-`Thread` sharing and transparent physical dormancy. |
| **`destroy_machine` / `detach_machine`** | **`managed`**: call `await manager.get(ref).delete()` (`NotFoundError` is idempotent success) and confirm `NotFoundError` via bounded `inspect()` polling before marking `destroyed` (or clean `local_layout` directory pair); **`attached`**: release local handles/bindings and mark `detached` synchronously without touching the external host. | Invoked by Stage-2 `retire` or Stage-3 `tombstone`; overrides `awake_until`. |
| **`fork_machine` / `create_snapshot`** | Dispatches by structured `ForkCapabilities` ([../opensol/README.md](../opensol/README.md) **O6**): native `sandbox.fork(...)` / native immutable fork point when supported, or backend-specific `filesystem_only` fallback where configured; fails closed (`400 unsupported`) whenever explicitly requested fidelity exceeds capability, and enforces §2.4 hygiene (`GET /v1/state` -> `409 machine_busy`, post-fork `POST /v1/reset-ephemeral`). | Concepts remain implementation-agnostic; responses always report honest `actual_fidelity`. |

### 2.3 Single-Truth Capability Projection & Generalized Worker Idle Stopper

`MachineCapabilities` ([04-machine-and-stub.md](./04-machine-and-stub.md) §2.3) is projected directly from OpenSOL's local zero-I/O `.capabilities()` plus (when Tier-2 daemon is enabled) `GET /v1/capabilities`:

- **`sleep_behavior`**: `SandboxCapabilities.stop is None` -> `"never"`; `stop.preserves_memory == true` -> `"hibernate_on_idle"`; `stop.preserves_memory == false` -> `"ephemeral"`.
- **Generalized Worker Idle Stopper**: Scans `status = 'active' AND ownership_mode = 'managed' AND last_used_at < now() - idle_stop_ttl AND (awake_until IS NULL OR awake_until < now())` for **every** backend projecting `sleep_behavior == "ephemeral"` (regardless of vendor name) and invokes `sandbox.stop()` while keeping logical `status = 'active'`.
- **Layer-1 `keep_awake`**: For `hibernate_on_idle` backends supporting **O1** (`Sandbox.set_timeout`), pushes the extended deadline directly; for `ephemeral` backends, `voltagent_machines.awake_until` exempts the machine from the Idle Stopper; for `never` (`attached` / non-sleeping), honestly returns `supported: false`.
- **Forward-compatible parsing**: Never uses `extra="forbid"` when reading OpenSOL capabilities; unknown new fields pass through into `opensol_raw`, and missing fields fail closed to `false`/`None`.

Illustrative capability projection across current OpenSOL backends (not a closed enum — any new OpenSOL backend works identically):

| Illustrative OpenSOL Backend | Default `ownership_mode` | Projected `sleep_behavior` | Dormancy / `keep_awake` | Optional `ProcessManager` | Notes |
| --- | --- | --- | --- | --- | --- |
| **`local`** | `managed` (isolated dir pair) | `never` | Always-on (`supports_keep_awake = false`) | Composable `Pueue` / `Tmux` | Explicitly non-sandboxed (`opensol` `LocalConfig`); no Landlock wrapper |
| **`docker`** | `managed` | `ephemeral` | Generalized Worker Idle Stopper (`sandbox.stop()`) | Composable `Pueue` / `Tmux` | Container resource/network boundaries via `host_config` |
| **`e2b`** | `managed` | `hibernate_on_idle` | Native `auto_pause` TTL + `set_timeout` (**O1**) | Native `envd` (PTY + streaming + `SIGKILL`) | Supports native `memory_and_fs` `fork` |
| **`openshell`** | `managed` | `ephemeral` | Generalized Worker Idle Stopper (`sandbox.stop()`) | None | Native gRPC TLS/mTLS + Bearer in memory only |
| **`agent-sandbox`** (K8s) | `managed` | `ephemeral` | Generalized Worker Idle Stopper (Suspended CR, preserves PVC) | None | Optional `opensol_connection_config` (e.g. `SandboxdConfig`) |
| **`ssh`** | `attached` | `never` | Always-on (`supports_keep_awake = false`) | Composable `Pueue` / `Tmux` | `retire` -> `detached`, never touches external host |

### 2.4 Execution, Layered File Transfer, and Optional Layer-3 `ProcessManager`

- **Command execution (`exec`)**: Invokes `AsyncConnection.exec(...)` / `.shell(...)` with bounded output caps (`ExecRequest.max_output_bytes`, [../opensol/README.md](../opensol/README.md) **O4**). When `ProcessManager` is available and cancellable execution is requested, uses `AsyncProcessManager.spawn()` + `kill()`/`signal(15)`; otherwise honors OpenSOL's `cancellation = "no_target_termination_guarantee"` contract and leaves `voltagent_tool_effects(status="started")` honestly.
- **File transfer layering ([04-machine-and-stub.md](./04-machine-and-stub.md) §4)**:
  - Cross-`Machine` transfers, attachments, and large files flow through **`ArtifactStore` SPI** (direct pre-signed URLs / `kapy daemon` `/artifacts/*`, or Worker streaming bridge over OpenSOL **O4** `Connection.{download,upload}_file` / `{export,import}_archive` for air-gapped/daemonless sandboxes);
  - Interactive workspace browsing (`files/{list,read,write,upload,download}`) uses `packages/voltagent-machine/files` (`/v1/files/*`, full `list` + `os.Root`) when Tier-2 daemon is enabled, or capability-gated OpenSOL `Connection.transfer` (honestly declaring `capabilities.files.supports_list = false`) when daemonless.
- **Optional Layer-3 `ProcessManager`**: Strictly capability-gated from `AsyncProcessManager.capabilities()` (`terminal.screen`, `output.read`, `output.subscribe`). Tracked `ProcessRef`s are scoped to `thread_id` so `force` cancel terminates only that `Thread`'s processes on a shared `Machine`.

### 2.5 Upstream OpenSOL Capability Evolution

All capabilities needed from `packages/opensol` (strictly preserving OpenSOL's zero-control-plane 3-layer boundary) are tracked in **[../opensol/README.md](../opensol/README.md)**:
- **O1**: Layer-1 `Sandbox.set_timeout(duration)`
- **O2**: Layer-1 `Sandbox.expose_port(port) -> ExposedEndpoint`
- **O3**: Top-level `opensol.list_backends()` & zero-I/O `config.inspect_capabilities()`
- **O4**: Layer-2 `ExecRequest.max_output_bytes` & capability-gated `Connection.transfer` (`file` / `archive` streams)
- **O5**: `SandboxInfo.expires_at` / `idle_timeout_seconds`
- **O6**: Structured `ForkCapabilities { preserves_memory, supports_immutable_point }`

Explicitly excluded from OpenSOL: **Landlock** inside `LocalConfig` (an independent OS sandbox implementation) and a **Layer-4 POSIX FileSystem**.

---

## 3. Guest Library (`packages/voltagent-machine`), Host Executables, and OAR Wiring

### 3.1 Pure Go Composable Library & Pluggable Module Architecture

`packages/voltagent-machine` is shipped strictly as an importable **pure Go library** (`CGO_ENABLED=0`, zero `internal/` isolation and zero `cmd/` entrypoint) so host products compile and run their own branded Machine binary inside containers — e.g. Kapy packages `apps/kapy/daemon` -> `/usr/local/bin/kapy` (`kapy daemon`, configured via `VOLTAGENT_MACHINE_DAEMON_BINARY=/usr/local/bin/kapy` and `VOLTAGENT_MACHINE_DAEMON_ARGS=daemon`).

- **Retained composable subpackages**: `tunnel`, `proxy`, `files`, `oar`, `httpx` (all importable independently).
- **Pluggable optional `files` and `oar` modules**:
  - `Config.Validate()` enforces `FilesRoot`/`FilesMode` and `OARSessionsRoot` **only when the respective module is enabled** (removing mandatory global coupling so hosts can build tunnel-only or tunnel+files daemons).
  - `NewDaemon()` and `BuildControlHandler()` accept `nil` `files.Handler` / `oar.Manager`, skip registering disabled `/v1/files/*` or `/v1/oar/*` routes, and report `enabled: false` in `GET /v1/capabilities`.
- **`files` subpackage scope**: Focused on interactive workspace browsing (`list`), bounded `offset`/`limit` previews, and `os.Root` symlink-escape-safe streaming reads/writes — complementing OpenSOL **O4** `Connection.transfer`.
- **Zero hardcoded env-prefix assumptions**: `oar/manager.go` contains no hardcoded `VOLTAGENT_MACHINE_CONTROL_TOKEN` constant; forbidden child env keys are driven exclusively by injected `Config.ForbiddenOAREnvVars` / `oar.Config.ForbiddenEnvVars` (`ParseConfig` automatically adds `<PREFIX>_CONTROL_TOKEN` for every configured `EnvPrefix`).
- **Explicit exclusion of Linux Landlock**: OS-level sandbox implementations such as Linux Landlock belong to independent sandbox backends, not the in-guest control library (zero Landlock flags, probes, or `/tmp` path restrictions). `oar` maintains strictly process-level isolation: Unix `Setpgid` process groups, per-thread `0700` `session_dir` strictly outside `$HOME`, and minimal stripped child environments.
- **Explicit non-goals**: Never add `/v1/exec`, `/v1/processes/*`, `/v1/jobs/*`, tmux wrappers, or vendor business routes.

### 3.2 Control-Plane Endpoints (`GET /v1/capabilities`, `GET /v1/state`, `POST /v1/reset-ephemeral`)

All `/v1/*` routes enforce constant-time Bearer authentication (only `GET /healthz` is unauthenticated):

1. **`GET /v1/capabilities`**: Single-truth static guest capability introspection (projected into `MachineCapabilities` §2.3, zero Landlock fields):
   ```json
   {
     "app_name": "kapy daemon",
     "tunnel": { "enabled": true, "proxy_uds_enabled": true },
     "files": { "enabled": true, "mode": "rw" },
     "oar": { "enabled": true },
     "extra_capabilities": {}
   }
   ```
   `machine.Config` exposes optional `ExtraCapabilities map[string]any` (symmetric with `ExtraControlRoutes`) for host extensions.
2. **`GET /v1/state`**: Lightweight read-only active runtime counts (`{"active_tunnels": N, "active_oar_sessions": M}`), queried by Worker before `memory_and_fs` forks/snapshots to enforce `409 machine_busy` ([04-machine-and-stub.md](./04-machine-and-stub.md) §2.4).
3. **`POST /v1/reset-ephemeral`**: Invoked by Worker upon first taking over a `memory_and_fs`-derived child `Machine` (optional body `{"purge_oar_session_dirs": true}`):
   - Calls **`tunnel.Manager.Reset()`**: revokes all inherited active tunnels, cancels cloned WS/H2 streams & reconnect grace timers, clears `byID` / `byTokenHash`, and deletes `<RuntimeDir>/tunnels/*` `0600` token files while keeping `tunnel.Manager` open;
   - When `oar` is enabled, calls **`oar.Manager.Reset(purgeSessionDirs)`**: terminates all cloned OAR child process groups (`SIGTERM -> SIGKILL`), clears the in-memory session registry, and when `purge_oar_session_dirs=true` clears `<OARSessionsRoot>/*` so the derived child never inherits another `Thread`'s `machine_local` Checkpoint;
   - Keeps control-plane, Loopback TCP proxy, and UDS proxy listeners alive to serve the child immediately.

### 3.3 Capability-Driven Daemon Dialing (Zero Vendor Modes) & OAR Wiring

Worker dials the guest daemon using `DaemonDialConfig.mode` (zero vendor-specific dial modes like `docker_net`/`e2b_port`/`k8s_service`):

| `DaemonDialConfig.mode` | Worker Outbound Dial Resolution (Zero Worker Inbound Ports) |
| --- | --- |
| **`none`** | Tier-1 OpenSOL-only mode; no guest daemon dialed |
| **`opensol_expose`** | Calls OpenSOL Layer-1 **`Sandbox.expose_port(port)`** ([../opensol/README.md](../opensol/README.md) **O2**) to obtain `{ url, headers, tls_ca? }` with zero vendor branching |
| **`direct_http`** | Resolves `endpoint_template` (e.g., `http://{host}:{port}` or direct service URL) + `extra_headers` |
| **`local_uds`** | Local UDS / loopback endpoint for `local` backend |
| **`ssh_forward`** | Lease-scoped `ssh -W` / local port forward for `attached` SSH hosts |

When `harness.type == "oar"`, `voltagent-worker` acquires the single `is_execution_host = true` (`rw`) `Machine`, dials the guest daemon, verifies `oar.enabled == true` via `GET /v1/capabilities`, allocates a turn-scoped `TransportTunnel`, and opens/resumes `voltagent-oar-runner` with:
- `cwd = /workspace`, isolated `0700` `session_dir` strictly outside `$HOME` (e.g., `/var/lib/kapy/harness-sessions/<thread_id>`);
- `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` / `GEMINI_BASE_URL` -> `http://127.0.0.1:<port>/llm/{provider}` authenticated solely via the `0600` `tunnel_token` file (zero real API keys inside the `Machine`);
- MCP endpoints -> `http://127.0.0.1:<port>/mcp/runtime` and `/mcp/ext/{server_id}` (with optional `voltagent-mcp-stdio-bridge` for stdio-only CLIs);
- Upfront OAR capability negotiation (`supports_mid_turn_steer`, `supports_compact`, `supports_pre_tool_effect_local`) and deterministic degradation (`steer -> after_turn | interrupt`).
- Retiring, detaching, replacing, or losing `host_machine_id` invalidates only the disposable `machine_local` Checkpoint and rebuilds cleanly on next wake via `Channel Replay Projection` ([02-agent-loop.md](./02-agent-loop.md) §2.3).
