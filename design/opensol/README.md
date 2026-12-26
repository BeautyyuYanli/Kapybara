# OpenSOL Infrastructure Primitive Layer Design & Evolution (`packages/opensol`)

Back to Global Overview: [../README.md](../README.md) · Kaly OpenSOL Runtime Integration: [../kaly/06-opensol-machine-runtime.md](../kaly/06-opensol-machine-runtime.md) · Package README: [../../packages/opensol/README.md](../../packages/opensol/README.md) · Rust Core Capabilities: [../../packages/opensol/crates/core/src/capabilities.rs](../../packages/opensol/crates/core/src/capabilities.rs)

> **Design Scope**: Specifies the architectural boundaries, capability contract, and upstream evolution (**O1–O6**) of `packages/opensol` (Rust async core + PyO3 Python bindings) so upper runtimes such as Kaly can consume sandbox backends and protocol features with **zero vendor hardcoding**.

---

## 1. Core Positioning and Design Invariants

`packages/opensol` is a **pure, host-agnostic sandbox and remote execution primitive layer** modeled after OpenDAL's honest-capability philosophy:

1. **Zero Control Plane, Zero Upper-Layer Concepts**: OpenSOL has zero dependency on or knowledge of Kaly, Kapy, Dify, `ResourceGroup`, `Thread`, `ArtifactStore`, billing, or multi-tenant governance.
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

## 2. Upstream Protocol & Capability Evolution (O1–O6)

The following six extensions fill genuine infrastructure gaps without violating OpenSOL's 3-layer zero-control-plane boundary:

| ID | Capability Extension | Problem Solved for Upper Runtimes | OpenSOL Contract |
| --- | --- | --- | --- |
| **O1** | **Layer 1 `Sandbox.set_timeout(duration)`** | Cleanly supports Layer-1 `keep_awake(duration)` and active lease renewal without misusing `sandbox.start()` | `SandboxCapabilities.set_timeout: bool` + `Sandbox.set_timeout(timeout: Duration)` (`true` on E2B via `POST /sandboxes/{id}/timeout`; `false` on backends without native timeout extension) |
| **O2** | **Layer 1 Port Exposure / Endpoint Resolution (`expose_port`)** | Allows upper runtimes to resolve sandbox HTTP preview endpoints with **zero vendor branching** | `SandboxCapabilities.port_exposure: bool` + `Sandbox.expose_port(port: u16) -> ExposedEndpoint { url, headers, tls_ca? }` (`Error::unsupported` when `false`) |
| **O3** | **Top-Level Backend Discovery & Aggregated Static Capabilities** | Lets upper runtimes and UIs automatically discover OpenSOL backends and project complete static capabilities in one local zero-I/O call | `opensol.list_backends() -> list[BackendDescriptor]` + zero-I/O `config.inspect_capabilities() -> FullCapabilities` |
| **O4** | **Layer 2 `ExecRequest.max_output_bytes` & Capability-Gated `Connection.transfer`** | 1) Prevents oversized command outputs from exhausting caller memory;<br/>2) Provides last-mile single-file and archive streaming for sandboxes (bridging cleanly to an upper-layer `ArtifactStore`) | 1) `ExecRequest.max_output_bytes: Option<usize>` + `ExecResult.truncated: bool`;<br/>2) `ConnectionCapabilities.transfer: Option<TransferCapabilities { file: bool, archive: bool }>` + `download_file`/`upload_file` and streaming `export_archive`/`import_archive` |
| **O5** | **`SandboxInfo` Vendor-Known Timeout Metadata** | Lets upper runtimes align lease renewal cadence with real provider expiry instead of hardcoding `300s` | `SandboxInfo.expires_at: Option<DateTime<Utc>>` and `idle_timeout_seconds: Option<u64>` (`None` when unknown) |
| **O6** | **Structured `ForkCapabilities` (Symmetric with `StopCapabilities`)** | Allows upper runtimes to honestly project `ForkFidelity` and distinguish live `Fork` from native immutable fork points (`Snapshot`) without vendor checks | `pub fork: Option<ForkCapabilities>` where `ForkCapabilities { preserves_memory: bool, supports_immutable_point: bool }` |

---

## 3. Explicit Non-Goals (Strict Architectural Boundaries)

1. **No Landlock Policy Knob in `LocalConfig`**: OpenSOL's `Local` adapter is explicitly non-sandboxed host execution; OS-level sandboxes belong to standalone sandbox backends rather than a toggle on `LocalConfig`.
2. **No Layer-4 POSIX `FileSystem`**: OpenSOL strictly maintains three layers (`SandboxManager` / `Connection` / `ProcessManager`). Layer-2 `Connection.transfer` (**O4**) is intentionally limited to restrained byte and archive streaming and never emulates directory listing, `stat`/`chmod`, or ignore rules.
3. **No Control-Plane Lifecycle or Policy Logic**: Idle stoppers, ownership modes (`managed` vs. `attached`), cross-group mounting, `ArtifactStore` buses, and silent fidelity fallbacks belong strictly to upper-layer control planes (e.g., Kaly Server), never inside `packages/opensol`.
