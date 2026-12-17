# Machine + OpenSOL Unification — Implementation Delivery Report

Authoritative specifications:
- [machine-opensol-unification.md](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/design/kaly/overlays/machine-opensol-unification.md)
- [design/opensol/README.md](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/design/opensol/README.md)

This implementation unifies Kaly's `Machine` runtime, OpenSOL's three-layer sandbox/connection/process substrate, the host-embedded `kaly-machine` Go daemon, and Kapy's control plane and UI around capability-driven contracts with no backward-compatibility shims or legacy aliases.

---

## 1. Interfaces & Contracts

### 1.1 OpenSOL Rust Core, Adapters, & Python Bindings (`O1–O6`)
- **Layer-1 Sandbox & Backend Metadata** ([packages/opensol/crates/core/src/backend.rs](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/packages/opensol/crates/core/src/backend.rs), [packages/opensol/crates/core/src/capabilities.rs](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/packages/opensol/crates/core/src/capabilities.rs), [packages/opensol/bindings/python/python/opensol/_native.pyi](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/packages/opensol/bindings/python/python/opensol/_native.pyi)):
  - **O1 (`Sandbox.set_timeout`)**: Extends or resets a sandbox's native idle/lifetime timeout via `set_timeout(duration)` when declared in `SandboxCapabilities.set_timeout`; unsupported backends fail closed with `Unsupported`.
  - **O2 (`Sandbox.expose_port`)**: Exposes a guest TCP port and returns a structured `ExposedEndpoint { url, headers, tls_ca }`, removing caller-side vendor URL templates for port-forwarding providers.
  - **O3 (`list_backends()` & zero-I/O `inspect_capabilities()`)**: Exposes deterministic backend registry discovery (`BackendDescriptor`) and zero-I/O capability inspection on `BackendConfig` before constructing any live client or performing network calls.
  - **O5 (`SandboxInfo` liveness telemetry)**: Adds optional `expires_at` (RFC 3339) and `idle_timeout_seconds` to `SandboxInfo`.
  - **O6 (`ForkCapabilities`)**: Replaces the boolean fork flag with structured `ForkCapabilities { preserves_memory, supports_immutable_point }`, cleanly distinguishing memory+filesystem fork from filesystem-only derivation and immutable snapshot points.
- **Layer-2 Connection Execution & Transfer (`O4`)**:
  - `ExecRequest` accepts `max_output_bytes`; `ExecResult` reports `truncated: bool` when output is capped.
  - `Connection.transfer()` provides capability-gated streaming `download_file`, `upload_file`, `export_archive`, and `import_archive` (`TransferCapabilities { file, archive }`). Backends without transfer capabilities omit `transfer` and reject transfer calls with `Unsupported`.
  - Layer-2 remains strictly execution + data transfer; OpenSOL retains its three-layer zero-control-plane boundary (no guest daemon orchestration, tunnels, OAR, or OS-level Landlock wrappers).
- **Breaking Contract Changes**:
  - `SandboxCapabilities.fork` changed from `bool` to structured `Option<ForkCapabilities>`.
  - `Sandbox.expose_port` returns `ExposedEndpoint` rather than a bare URL string.
  - Linux Landlock and host-side filesystem abstractions are removed from OpenSOL.

### 1.2 Go Machine Daemon (`kaly-machine` & `kapy daemon`)
- **Forward Control Plane** ([packages/kaly-machine/daemon.go](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/packages/kaly-machine/daemon.go)):
  - Unauthenticated `GET /healthz` and Bearer-authenticated `/v1/*`:
    - `GET /v1/capabilities` -> `{ app_name, tunnel: { enabled, proxy_uds_enabled }, files: { enabled, mode }, oar: { enabled }, extra_capabilities }`
    - `GET /v1/state` -> `{ active_tunnels, active_oar_sessions }`
    - `POST /v1/reset-ephemeral` -> optional `{ purge_oar_session_dirs }` body returning `{ reset, tunnels_cleared, oar_sessions_terminated, oar_session_dirs_purged }`
    - Tunnel lifecycle (`/v1/tunnels/*`), optional `os.Root`-bounded workspace files (`/v1/files/*`, `rw` or `ro`), and optional OAR session lifecycle (`/v1/oar/sessions/*`).
- **Breaking Removals**:
  - `/v1/exec`, `/v1/processes/*`, `/v1/jobs/*`, Linux Landlock wrappers (`--oar-landlock` / `oar_landlock`), and hardcoded vendor token environment variables are removed.
  - `files` and `oar` modules are independently toggleable; disabled modules return `404` and advertise `enabled: false` in `GET /v1/capabilities`.

### 1.3 Kaly Gateway HTTP API & SPI
- **Machine & Backend Routes** ([apps/kaly/server/src/kaly/gateway/routes_machines.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/src/kaly/gateway/routes_machines.py), [apps/kaly/server/src/kaly/gateway/schemas.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/src/kaly/gateway/schemas.py)):
  - `GET /v3/machine-backends`: Dynamically enumerates installed OpenSOL backends and their zero-I/O capability descriptors.
  - `POST /v3/resource-groups/{group_id}/machines`: Unified creation and attachment endpoint accepting open `backend_type`, `ownership_mode` (`"managed" | "attached"`), structured `options.machine_profile`, and optional `source` (`{ kind: "snapshot" | "machine", ... }`) with requested `fidelity` (`"auto" | "memory_and_fs" | "filesystem_only"`). Returns honest `actual_fidelity` and projected `capabilities`.
  - `POST /v3/machines/{machine_id}/fork`: Live-forks a managed machine into a new mutable child machine (`201 Created`) with explicit `actual_fidelity`; returns `409 machine_busy` when `memory_and_fs` derivation is attempted while guest tunnels or OAR sessions are active, and `400 unsupported` for `"attached"` machines.
  - `POST /v3/machines/{machine_id}/snapshots` & `DELETE /v3/snapshots/{snapshot_id}`: Creates and deletes logical immutable fork points decoupled from the source machine's lifetime; rejects `"attached"` machines fail-closed with `400 unsupported` before backend dispatch.
  - `POST /v3/machines/{machine_id}/keep-awake`: Extends (`keep_awake_seconds > 0`) or clears (`keep_awake_seconds = 0`) physical liveness for managed machines; rejects `"attached"` machines with `400 unsupported`.
  - `POST /v3/machines/{machine_id}/exec`: Executes via OpenSOL `Connection.exec`, propagates `max_output_bytes` / `truncated`, and updates persisted `awake_until` only for managed machines when `keep_awake_seconds` is explicitly supplied (`0` clears `awake_until`, `None` preserves existing `awake_until`).
  - `POST /v3/machines/{machine_id}/files/{list,read,write,upload,download}`: Layered file operations with strict capability gating (`ro` blocks writes/uploads; unavailable transfer/daemon returns `400 unsupported`).
  - `POST /v3/machines/{machine_id}/retire`: Destroys `"managed"` machines (`status -> "destroyed"`) and detaches `"attached"` machines (`status -> "detached"`) without terminating the external host/sandbox.
  - `POST /v3/revocations` ([apps/kaly/server/src/kaly/gateway/routes_governance.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/src/kaly/gateway/routes_governance.py)): Supports scoped credential and runtime cache eviction by `profile_ids`, `machine_ids`, `resource_group_ids`, and `namespace`, broadcasting revocations to all workers over Redis Pub/Sub.
- **Error Mapping & URL Validation**:
  - Invalid dial URLs (missing host, non-HTTP schemes with or without `://`, ASCII control characters or whitespace, invalid ports/IPv6) and invalid `tunnel_id` values fail closed with `MachineConfigError` (`400`).
  - Unresponsive guest daemons, failed capability probes, or lost external backends fail closed with `MachineUnavailableError` (`503`) or `410 machine_lost`.
  - OpenSOL `Unsupported` errors map consistently to `MachineUnsupportedError` (`400 unsupported`).
- **SPI Contracts** ([apps/kaly/server/src/kaly/spi/protocols.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/src/kaly/spi/protocols.py)):
  - Admission and machine-profile SPI contracts carry three-part orthogonal profiles (`opensol_config`, optional `opensol_connection_config` / `opensol_process_manager_config`, and `daemon_dial`) plus `ownership_mode`, eliminating vendor-specific profile fields.

### 1.4 Kaly Agent Machine Tools & Prompt Deltas
- **Capability-Mapped Tool Families** ([apps/kaly/server/src/kaly/loop/tools.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/src/kaly/loop/tools.py)):
  - `exec`: `machine_exec`
  - `files`: `machine_files_list`, `machine_files_read`, `machine_files_write`
  - `liveness`: `machine_keep_awake`
  - `derivation`: `machine_fork`, `machine_snapshot`
  - `processes` (Layer-3 OpenSOL `ProcessManager` & `Terminal`): `machine_process_spawn`, `machine_process_inspect`, `machine_process_wait`, `machine_process_list`, `machine_process_input`, `machine_process_signal`, `machine_process_kill`, `machine_process_output_read`, `machine_terminal_screen`, `machine_terminal_tail`
  - `remote_machines` (OAR mode): `remote_machine_exec`, `remote_machine_files_list`, `remote_machine_files_read`, `remote_machine_files_write`
- **Authorization & Policy Enforcement**:
  - Every agent machine tool enforces the caller thread's `(namespace, resource_group_id)` boundary before dispatch, blocking cross-ResourceGroup access.
  - Tool availability and execution respect the intersection of backend/daemon capabilities, per-agent policy overrides (`allow`, `deny`, `require_approval`), and `ownership_mode` (e.g., `machine_keep_awake`, `machine_fork`, and `machine_snapshot` fail closed on `"attached"` machines).

### 1.5 Kapy Backend & Frontend Contracts
- **Orthogonal Machine Profiles API** ([apps/kapy/backend/src/kapy/api/config_routes.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/backend/src/kapy/api/config_routes.py), [apps/kapy/backend/src/kapy/api/schemas.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/backend/src/kapy/api/schemas.py)):
  - `GET/POST/PATCH/DELETE /api/machine-profiles` replaces legacy flat `config_json` / `default_spec_json` / `transport_dial_mode` schemas with orthogonal `backend`, `ownership_mode`, `opensol_config`, `default_sandbox_spec`, optional `opensol_connection_config` & `opensol_process_manager_config`, and `daemon_dial` (`mode: "none" | "local_uds" | "opensol_expose" | "direct_http" | "ssh_forward"`).
- **Machine & Backend Proxy Routes** ([apps/kapy/backend/src/kapy/api/proxy_routes.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/backend/src/kapy/api/proxy_routes.py)):
  - Proxies `GET /api/machine-backends`, `POST /api/machines/{machine_id}/fork`, `POST /api/machines/{machine_id}/snapshots`, `DELETE /api/snapshots/{snapshot_id}`, `POST /api/machines/{machine_id}/keep-awake`, `POST /api/machines/{machine_id}/retire`, and layered `/api/machines/{machine_id}/files/*` routes directly to Kaly Gateway.

---

## 2. Underlying Data Models & Storage

### 2.1 Kaly PostgreSQL Schema (`0002_machine_opensol_unification`)
Migration: [0002_machine_opensol_unification.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kaly/server/migrations/versions/0002_machine_opensol_unification.py)
- **`kaly_machines`**:
  - Adds `ownership_mode TEXT NOT NULL DEFAULT 'managed'` (`CHECK (ownership_mode IN ('managed', 'attached'))`).
  - Expands `status` CHECK constraint to the honest four-state lifecycle: `'active'`, `'retired'`, `'destroyed'`, `'detached'`.
  - Adds non-cascading `parent_machine_id TEXT NULL` (lineage pointer for live-forked machines) and `detached_at TIMESTAMPTZ NULL`.
  - `backend_type` remains an open string validated dynamically against registered OpenSOL backends rather than a fixed vendor enum.
- **`kaly_snapshots`**:
  - Stores logical immutable fork points decoupled from source machine lifetimes: `snapshot_id` (PK), `namespace`, `resource_group_id`, nullable `source_machine_id`, `backend_type`, `snapshot_ref`, `actual_fidelity` (`CHECK IN ('memory_and_fs', 'filesystem_only')`), `label`, `metadata_json` (JSONB), and `created_at`, indexed by `(namespace, resource_group_id)` and `(source_machine_id)`.
- **`kaly_thread_checkpoints`**:
  - Adds `last_machine_state_digest TEXT NULL` to track the last machine/capability state digest rendered to the LLM per thread.

### 2.2 Kapy Schema (`0002_orthogonal_machine_profiles`)
Migration: [0002_orthogonal_machine_profiles.py](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/backend/migrations/versions/0002_orthogonal_machine_profiles.py)
- In-place, data-preserving online upgrade (PostgreSQL and SQLite) on `kapy_machine_profiles`:
  - Adds `ownership_mode`, `opensol_config_json`, `default_sandbox_spec_json`, `opensol_connection_config_json`, `opensol_process_manager_config_json`, and `daemon_dial_json`.
  - Migrates legacy vendor dial modes (`docker_net`, `e2b_port`, `openshell_expose` -> `opensol_expose`; `k8s_service` -> `direct_http`), strips legacy Kaly-only/Landlock keys out of `opensol_config_json` into `daemon_dial_json` or `opensol_connection_config_json`, and drops `config_json`, `default_spec_json`, and `transport_dial_mode`.
  - Fails fast in offline `--sql` mode because live JSON payload transformation requires online execution.

### 2.3 Ownership, Caching, & Security Invariants
- **Boot vs. Tenant Profile Isolation**: Full-field deterministic fingerprinting (`MachineBackendProfile`, including `default_sandbox_spec`, `opensol_*`, `daemon_dial`, and canonicalized sets) separates boot-registered static profiles from dynamic tenant/per-machine credentials so scoped `evict_credentials()` and unscoped `evict_all()` never leak tenant secrets across revocations.
- **Daemon Capabilities Cache Isolation**: Per-machine cached daemon capabilities are keyed by `(DaemonCapabilities, endpoint_dial_fingerprint, profile_fingerprint)`. Default-profile swaps, profile updates, and evictions invalidate affected entries; ad-hoc `profile=` or `dial_mode=` overrides never overwrite or bleed into a machine's bound profile capabilities.
- **Snapshot & Archive Hygiene**: Tar and directory snapshot sanitization strips unsafe symlinks (including chained/forward-referenced escapes and excluded-path aliases), hardlinks, special device nodes, and excluded runtime directories before archive creation or extraction.
- **Artifact Storage**: `KapyArtifactStore` supports local and S3-compatible object storage backends for artifact transfer and snapshot payload persistence without exposing storage implementation details in `kaly_snapshots`.

---

## 3. Lifecycles

### 3.1 Machine Ownership & Four-State Lifecycle
- **`managed` machines**: Created by Kaly via OpenSOL Layer-1 `SandboxManager` (or managed local workspace layout when no Layer-1 sandbox manager exists), optionally initialized from a snapshot or forked from an active parent machine. Stopped-on-create sandboxes are started automatically before returning an active handle. Retirement terminates the underlying sandbox/daemon and transitions `status` to `"destroyed"`.
- **`attached` machines**: Attached to an existing external sandbox/host/endpoint without creating or owning its physical lifecycle. Retirement transitions `status` to `"detached"` (recording `detached_at`), evicts local runtime caches/tunnels/forwards, and leaves the external host untouched. Lifecycle mutations (`keep-awake`, `fork`, `snapshot`) fail closed with `400 unsupported`.

### 3.2 Physical Liveness (`keep_awake_seconds`) & Idle Sleep
- `keep_awake_seconds` controls physical sandbox liveness (vs. sleep/hibernation), independent of control-plane lease lifetime:
  - Backends advertising OpenSOL O1 `set_timeout` extend physical timeout natively (honoring O5 `expires_at` non-shortening semantics and per-profile idle caps).
  - Backends without native `set_timeout` fall back to the Worker Idle Stopper, which paginates active managed machines with per-profile idle TTLs and stops/suspends machines once `awake_until` and activity watermarks expire.
  - Passing `keep_awake_seconds=0` clears `awake_until` and broadcasts keep-awake cancellation across workers via Redis so in-flight keepalive heartbeats terminate immediately.

### 3.3 Pooled OpenSOL Clients, Leases, & Tier-2 Daemon Dialing
- `OpenSolMachineRuntime` pools OpenSOL `AsyncBackend` instances by `(profile_id, credential_fingerprint)` and issues scoped `MachineLease` contexts with optional lease-scoped keepalive heartbeats.
- Tier-2 Go daemon dialing is driven purely by `daemon_dial.mode` without vendor branching:
  - `local_uds`: Launches or reuses a local `kapy daemon` subprocess bound to loopback + `0600` UDS proxy, authenticating with a per-daemon token and probing `GET /v1/capabilities`.
  - `opensol_expose`: Calls OpenSOL O2 `Sandbox.expose_port(remote_port)` and dials the returned `ExposedEndpoint` (merging endpoint headers and TLS CA).
  - `direct_http`: Formats `endpoint_template` or `connection_endpoint` (handling `host:port`, `[ipv6]:port`, and bare IPv6) and probes `GET /v1/capabilities`.
  - `ssh_forward`: Launches or reuses a hardened `ssh -N -L` subprocess with continuously drained bounded stderr (or dials an explicit `endpoint_template`).
  - `none`: Disables Tier-2 daemon dialing; all machine operations operate strictly through OpenSOL Layer-1/2/3.
- Reuse fast paths restore cached daemon capabilities after cache eviction and terminate/evict broken managed subprocesses cleanly on probe failure.

### 3.4 Unified Fork & Snapshot Derivation
- Live `fork` and logical `snapshot` share one capability-driven derivation pipeline based on OpenSOL O6 `ForkCapabilities`:
  - `memory_and_fs` derivation checks guest daemon `GET /v1/state` first and fails closed with `409 machine_busy` if `active_tunnels > 0` or `active_oar_sessions > 0`.
  - Every derived child machine with a Tier-2 daemon executes `POST /v1/reset-ephemeral` (`purge_oar_session_dirs: true`) so forked children never inherit stale tunnels or OAR session directories.
  - When native immutable snapshot points are unavailable, filesystem-only derivation uses OpenSOL O4 archive transfer (`export_archive` / `import_archive`) or sanitized local copy, reporting `actual_fidelity = "filesystem_only"` honestly.

### 3.5 Process PTY Tracking & Scoped Cleanup
- Layer-3 `ProcessManager` operations track per-`(machine_id, pid)` PTY hints with bounded LRU eviction and monotonic generation fencing: authoritative `spawn` / `forget` / `prune` mutations advance mutation generations for PID-reuse safety, while read-only `list` / `inspect` polls never advance mutation generations or defeat concurrent `wait` / `kill` / `prune` evictions.
- On revocation, machine retirement, or runtime shutdown (`aclose()`), affected pooled OpenSOL backends, daemon capability caches, managed daemon/SSH-forward process groups, and active keepalive heartbeats are terminated and evicted cleanly.

---

## 4. Other Externally Observable Behavior

- **Layered File Transfer Routing**: File uploads/downloads route automatically in capability order — OpenSOL Layer-2 `Connection.transfer.file` (O4) when supported, falling back to Tier-2 daemon `/v1/files/*` when enabled (`ro` permits reads/downloads only), and returning `400 unsupported` when neither channel is available.
- **Stable LLM Tool Definitions & Prompt State Deltas**: The LLM tool schema list stays frozen for the lifetime of a thread session to preserve prompt-cache stability. When bound machines, statuses, or effective capabilities change between turns, Kaly computes a deterministic digest against `kaly_thread_checkpoints.last_machine_state_digest` and injects a `<machine_state_update>` prompt delta rather than mutating tool definitions.
- **Kapy UI Behavior** ([MachinesPanel.vue](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/frontend/src/views/MachinesPanel.vue), [SettingsMachineProfilesTab.vue](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/frontend/src/components/SettingsMachineProfilesTab.vue), [MachineFilesBrowser.vue](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/apps/kapy/frontend/src/components/MachineFilesBrowser.vue)):
  - Settings machine-profile management dynamically queries `GET /api/machine-backends` and edits three-part orthogonal profiles (`opensol_config`, `default_sandbox_spec`, optional Layer-2/3 configs, `daemon_dial`, and `ownership_mode`).
  - Machine creation submits structured `options.machine_profile`, supports `ownership_mode` and `source` (`snapshot` / `machine`), exposes live Fork / Snapshot / Keep-Awake / Retire-or-Detach controls gated on live `capabilities` and `ownership_mode`, and enforces read-only vs. read-write controls in the file browser.
- **Container & Production Compose Runtime**:
  - Guest containers run the host-branded `kapy` executable (embedding `packages/kaly-machine`) built via [kapy-machine.Dockerfile](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/deploy/docker/kapy-machine.Dockerfile), while [kaly-server.Dockerfile](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/deploy/docker/kaly-server.Dockerfile) builds the `--locked` OpenSOL PyO3 extension from the workspace with zero added external Cargo dependencies.

---

## 5. Deviations

None. All implemented interfaces, data models, lifecycles, and externally observable behaviors match [machine-opensol-unification.md](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/design/kaly/overlays/machine-opensol-unification.md) and [design/opensol/README.md](file:///home/beautyyu/.lody/repos/local---d9a2a3ade7e6/worktrees/e5ff0e04-520d-4b39-9741-208fbc9374ec/design/opensol/README.md).
