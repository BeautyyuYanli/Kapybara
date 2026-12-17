# OpenSOL Infrastructure Primitive Layer Design & Evolution (`packages/opensol`)

Back to Global Overview: [../README.md](../README.md) · VoltAgent OpenSOL Runtime Integration: [../voltagent/07-machine-opensol-and-transport.md](../voltagent/07-machine-opensol-and-transport.md) · Package README: [../../packages/opensol/README.md](../../packages/opensol/README.md) · Rust Core Capabilities: [../../packages/opensol/crates/core/src/capabilities.rs](../../packages/opensol/crates/core/src/capabilities.rs)

> **Design Scope**: This document specifies the architectural boundaries, capability contract, and planned upstream evolution (**O1–O6**) of `packages/opensol` (Rust async core + PyO3 Python bindings) so upper runtimes such as VoltAgent can consume new sandbox backends and protocol features with **zero vendor hardcoding**.

---

## 1. Core Positioning and Design Invariants

`packages/opensol` is a **pure, host-agnostic sandbox and remote execution primitive layer** modeled after OpenDAL's honest-capability philosophy:

1. **Zero Control Plane, Zero Upper-Layer Concepts**: OpenSOL has zero dependency on or knowledge of VoltAgent, Kapy, Dify, `ResourceGroup`, `Thread`, `Channel`, `ArtifactStore`, billing, or multi-tenant governance.
2. **Strictly Three Orthogonal Layers**:
   - **Layer 1 — `SandboxManager` / `Sandbox`**: Physical sandbox lifecycle (`list`, `create`, `inspect`, `start`, `stop`, `delete`, `fork`, plus **O1/O2/O5/O6**). Absent (`BackendCapabilities.sandboxes == None`) on non-lifecycle targets such as `ssh`, `local`, or standalone `envd`/`sandboxd`.
   - **Layer 2 — `Connection`**: Short-lived command execution (`exec` / `shell`) and capability-gated byte/archive transfer (**O4**).
   - **Layer 3 — `ProcessManager` (Capability-Optional)**: Long-running managed processes, output subscriptions, and terminal screens (`Pueue`, `Tmux`, `envd`), composed over a `Connection` or native backend daemon.
3. **Honest Capabilities, Never Silent Emulation**:
   - `.capabilities()` is strictly a **local, zero-I/O upper-bound description** (never a live target probe).
   - Unsupported operations fail closed with `Error::unsupported` rather than silently downgrading semantics or faking unsupported behavior.
4. **Config vs. Identity Separation**:
   - `BackendConfig` (carrying credentials, redacted in `repr`/`Debug`) and `SandboxSpec` are cleanly separated from credential-free `SandboxRef(backend, id)`.
   - Polymorphic deserialization (`BackendConfig.from_dict()` / `SandboxSpec.from_dict()`) enables upper runtimes to adopt new OpenSOL backends without maintaining closed vendor enums.

---

## 2. Planned Upstream Protocol & Capability Evolution (O1–O6)

The following six upstream extensions fill genuine infrastructure gaps without violating OpenSOL's 3-layer zero-control-plane boundary:

| ID | Capability Extension | Current State in `packages/opensol` | Problem Solved for Upper Runtimes | Target OpenSOL Contract |
| --- | --- | --- | --- | --- |
| **O1** | **Layer 1 `Sandbox.set_timeout(duration)`** | `e2b.rs` passes `sandbox_timeout` only on `create()`; `start()` hardcodes `DEFAULT_SANDBOX_TIMEOUT = 300` with no timeout extension API | Cleanly supports Layer-1 `keep_awake(duration)` and active lease renewal without misusing `sandbox.start()` | `SandboxCapabilities.set_timeout: bool` + `Sandbox.set_timeout(timeout: Duration)` (`true` on E2B via `POST /sandboxes/{id}/timeout`; `false` on backends without native timeout extension) |
| **O2** | **Layer 1 Port Exposure / Endpoint Resolution (`expose_port`)** | `openshell.proto` defines `ExposeService`/`ForwardTcp` (unwrapped); Docker container IPs, E2B port URLs, and K8s Services currently force vendor branching in upper runtimes | Allows upper runtimes (e.g., VoltAgent Worker) to dial guest daemons (`kapy daemon`) or preview HTTP services with **zero vendor branching** | `SandboxCapabilities.port_exposure: bool` + `Sandbox.expose_port(port: u16) -> ExposedEndpoint { url, headers, tls_ca? }` (never guesses addresses on backends without native protocol support; returns `Error::unsupported` when `false`) |
| **O3** | **Top-Level Backend Discovery & Aggregated Static Capabilities** | `BackendConfig.capabilities()` returns only the 4 entrance routing fields (`BackendCapabilities`); no `list_backends()` registry API exists, forcing callers to instantiate each layer to inspect full capabilities | Lets upper runtimes and UIs (e.g., VoltAgent / Kapy) automatically discover newly added OpenSOL backends and project complete static capabilities in one local call | `opensol.list_backends() -> list[BackendDescriptor]` + zero-I/O `config.inspect_capabilities() -> FullCapabilities` (aggregating `backend`, `sandbox_manager`, `connection`, and `process_manager` capability trees) |
| **O4** | **Layer 2 `ExecRequest.max_output_bytes` & Capability-Gated `Connection.transfer`** | `Connection.exec` buffers unbounded `stdout`/`stderr` in memory (OOM risk); native byte/archive channels (Docker `/archive`, E2B `envd /files`, SSH SFTP, Local) are not exposed over `Connection` | 1) Prevents oversized command outputs from exhausting Worker memory;<br/>2) Provides last-mile single-file and archive streaming for air-gapped or daemonless sandboxes (bridging cleanly to an upper-layer `ArtifactStore`) | 1) `ExecRequest.max_output_bytes: Option<usize>` + `ExecResult.truncated: bool`;<br/>2) `ConnectionCapabilities.transfer: Option<TransferCapabilities { file: bool, archive: bool }>` + `download_file`/`upload_file` and streaming `export_archive`/`import_archive` (backends lacking native support such as OpenShell / `sandboxd` honestly declare `transfer: None`) |
| **O5** | **`SandboxInfo` Vendor-Known Timeout Metadata** | `SandboxInfo` exposes only `sandbox`, `name`, `labels`, `state`, and `native_state` | Lets upper runtimes align lease renewal cadence with real provider expiry instead of hardcoding `300s` | `SandboxInfo.expires_at: Option<DateTime<Utc>>` and `idle_timeout_seconds: Option<u64>` (`None` when unknown/not applicable) |
| **O6** | **Structured `ForkCapabilities` (Symmetric with `StopCapabilities`)** | `SandboxCapabilities.fork` is currently a bare `bool` | Allows upper runtimes to honestly project `ForkFidelity` and distinguish live `Fork` from native immutable fork points (`Snapshot`) without vendor checks | Replace `fork: bool` with `pub fork: Option<ForkCapabilities>` where `ForkCapabilities { preserves_memory: bool, supports_immutable_point: bool }` (plus native immutable-point operations when `supports_immutable_point == true`) |

---

## 3. Explicit Non-Goals (Strict Architectural Boundaries)

To keep OpenSOL minimal, composable, and honest, the following concerns are **explicitly excluded**:

1. **No Landlock Policy Knob in `LocalConfig`**:
   - OpenSOL's `Local` adapter is explicitly documented as **non-sandboxed** host execution.
   - Linux Landlock is itself an independent OS-level sandbox implementation, not an optional toggle on `LocalConfig`. If Landlock isolation is desired in the future, it should be designed as a standalone sandbox backend rather than coupled into `LocalConfig`.
2. **No Layer-4 POSIX `FileSystem`**:
   - OpenSOL strictly maintains three layers (`SandboxManager` / `Connection` / `ProcessManager`) and will not grow a fourth filesystem layer.
   - Layer-2 `Connection.transfer` (**O4**) is intentionally limited to restrained byte and archive streaming — it never emulates directory listing (`list`), `stat`/`chmod`, `os.Root` path containment, or ignore/exclusion policies. Interactive workspace browsing and strong `os.Root` enforcement belong in guest runtime libraries such as `packages/voltagent-machine/files`.
3. **No Control-Plane Lifecycle or Policy Logic**:
   - Idle stoppers, ownership modes (`managed` vs. `attached`), cross-group sharing policies, `ArtifactStore` object buses, and silent fidelity fallbacks belong strictly to upper-layer control planes (e.g., VoltAgent Server), never inside `packages/opensol`.

---

## 4. Suggested Delivery Order

1. **Priority 1 (Unblocks Zero-Hardcoding VoltAgent Runtime)**: **O1** (E2B `set_timeout`), **O2** (`expose_port` for Docker / E2B / OpenShell), **O3** (`list_backends` + `inspect_capabilities`), and **O4** (`ExecRequest.max_output_bytes` + capability-gated `Connection.transfer`).
2. **Priority 2 (Incremental Precision & Native Snapshot Alignment)**: **O5** (`SandboxInfo` timeout metadata) and **O6** (structured `ForkCapabilities`). Because VoltAgent projects capabilities dynamically with fail-closed defaults and `opensol_raw` passthrough, Priority 2 capabilities activate automatically upon upgrading the `opensol` package.
