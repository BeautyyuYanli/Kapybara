# Implementation Report: VoltAgent Machine Runtime, OpenSOL Integration, and Reverse-H2 Transport (N5)

## 1. Interfaces and Contracts

### 1.1 Machine Runtime (`voltagent.machine`)

- **`MachineBackend` (`Protocol`) & `MachineBackendRegistry`**:
  - Async protocol defining `backend_type`, synchronous zero-I/O `capabilities() -> MachineBackendCapabilities`, `create(spec) -> MachineHandle`, `inspect(handle) -> MachineInspectResult`, `exec(handle, command, *, cwd, env, stdin, timeout_seconds, shell, max_output_bytes) -> ExecResult`, `keep_alive(handle, *, ttl_seconds) -> None`, `get_control_endpoint(handle, *, dial_mode) -> ControlEndpoint`, and idempotent `destroy(handle) -> None`.
  - Static capability metadata declares `sleep_behavior: Literal["never", "ephemeral", "hibernate_on_idle"]` (projected via `project_sleep_behavior` from OpenSOL `SandboxCapabilities["stop"]`, with no fake runtime sleep detection), `supported_dial_modes`, `supports_native_snapshot`, `supports_keep_awake`, `native_idle_ttl`, `default_idle_sleep_seconds`, and `max_keep_awake_seconds`.
  - Error hierarchy under `MachineError(code, message, details)`: `MachineLostError` (unrecoverable disappearance or terminal `failed`/`completed` state, never silently recreated), `MachineUnavailableError` (transient transport/timeout/permission/conflict/startup failures), `MachineConfigError` (invalid configuration or unsupported dial mode), `SnapshotError`, and `TransportdError(status_code, code, message)`.
  - `create_default_registry(...)` registers `OpenSolMachineBackend` instances for all 6 OpenSOL backend kinds (`local`, `docker`, `e2b`, `openshell`, `agent-sandbox`, `ssh`).
- **`OpenSolMachineBackend`**:
  - Lazily imports `opensol` at runtime (or accepts an injected `opensol_module`), constructing concrete provider `*Config` and `*SandboxSpec` dataclasses matching `packages/opensol/bindings/python/python/opensol/config.py`, attaching audit labels (`voltagent.namespace`, `voltagent.rg_id`, `voltagent.machine_id`), defaulting `auto_pause=True` for `e2b`, and providing built-in isolated `local` subprocess/workspace and `docker` CLI fallback adapters when `opensol` is unavailable (failing fast with `MachineUnavailableError` for remote backends without `opensol`).
  - Supports all 7 `TransportDialMode` values (`none`, `local_uds`, `docker_net`, `e2b_port`, `openshell_expose`, `k8s_service`, `ssh_forward`). `get_control_endpoint()` rejects `"none"` or unsupported modes with `MachineConfigError`.
- **`TransportdControlClient`**:
  - Async `httpx` client wire-compatible with Go `apps/voltagent/transportd` Forward Control Plane: unauthenticated `GET /healthz`, Bearer-authenticated `/v1/tunnels` CRUD, streaming `/v1/files/{list,read,write,upload,download}`, and `/v1/oar/sessions/*` (`create_oar_session`, `oar_prompt`, `oar_steer`, `oar_compact`, `oar_abort`, `delete_oar_session`, and SSE `stream_oar_events` honoring `after_seq`/`Last-Event-ID`, ignoring `: keepalive` comments, and terminating cleanly after `session_closed`).
- **`SnapshotBackend` & `PortableSnapshotBackend`**:
  - Async `create_snapshot(...) -> SnapshotMetadata` and `restore_snapshot(...) -> None` writing/reading `tar.zst` archives through Wave 1's `ArtifactStore` SPI (direct `LocalFsArtifactStore.write_blob`/`read_blob` or presigned HTTP PUT/GET for remote stores).
- **`KeepAwakeManager`**:
  - `keep_awake(backend, handle, requested_ttl_seconds, ...) -> KeepAwakeState`, `cancel(machine_id)`, `get_state(machine_id)`, `is_awake(machine_id)`, and `aclose()`.

### 1.2 Reverse-H2 Transport & ASGI Router (`voltagent.transport`)

- **`TunnelContext` & `ExternalMcpServerConfig`**:
  - Immutable per-tunnel runtime context injected into ASGI `scope["voltagent.tunnel"]` (`TUNNEL_SCOPE_KEY`), carrying `tunnel_id`, `namespace`, `resource_group_id`, `thread_id`, `machine_id`, `turn_id`, `fencing_token`, `runtime_config`, redacted `ephemeral_credentials`, `tool_policies`, `mcp_servers`, and `capabilities`.
- **`ReverseH2TunnelClient` & `TunnelDialConfig`**:
  - Connects outbound via binary WebSocket (`compression=None`, `Authorization: Bearer <control_token>`, duplicate-free optional `Host` override) to `ws(s)://<control_endpoint>/v1/tunnels/{tunnel_id}/stream` and runs `h2.connection.H2Connection(client_side=False)` as the HTTP/2 server over the WebSocket stream.
  - Multiplexes concurrent incoming H2 streams into any ASGI app with immediate unbuffered chunk flushing, inbound and outbound HTTP/2 flow-control enforcement, header sanitization (`authorization`, `x-tunnel-token`, `x-forwarded-*`, `proxy-*`, hop-by-hop stripped; `host` rewritten to `voltagent-transport.internal`), and forbidden HTTP/2 response header stripping.
- **`DoubleDecodeTraversalMiddleware` & `TransportRouter`**:
  - Rejects raw, percent-encoded, and multi-encoded path traversal (`..`, `%2e`, `%2f`, `%5c`, `\`, NUL bytes -> `400`/`403`) before routing.
  - Dispatches strictly by prefix: `/llm/*` (`LlmProxyApp`), `/mcp/runtime` (`RuntimeMcpApp`), `/mcp/ext/{server_id}` (`ExternalMcpProxyApp`), `/artifacts/*` (`ArtifactsProxyApp`), and `/host/*` (optional host ASGI mount from `register_host_asgi`, returning `404` when unregistered).
- **Route Handler Contracts**:
  - `LlmProxyApp`: Unbuffered HTTP/SSE proxy for OpenAI, Anthropic, and Gemini (`google`); strips client auth headers, resolves base URL and ephemeral credentials from `TunnelContext` (supporting both per-provider maps and Wave 1 `FileAdmissionProvider` primary-provider shapes with cross-provider leak prevention), enforces request body caps (`413`), maps pre-header upstream errors (`504`/`502`), and re-raises mid-stream errors after `response_started=True` so H2 resets the stream rather than emitting a truncated `200`.
  - `RuntimeMcpApp`: Streamable HTTP JSON-RPC 2.0 endpoint (`POST`, `GET` SSE keepalive, `DELETE`) decoupled from `voltagent.machine`. Exposes the 8 standard tools (`deliver_draft`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`, `list_attached_machines`, `machine_keep_awake`, `create_snapshot`, `request_user_approval`; default `"allow"`) and 6 policy-gated tools (`create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `update_channel_members`, `send_to_channel`; fail-closed default `"deny"`), supporting `"allow"`, `"deny"`, and `"require_approval"` via `RuntimeToolExecutor` (failing closed if no approval handler is configured), per-tunnel `Mcp-Session-Id` isolation, and `clear_tunnel_sessions(tunnel_id)`.
  - `ExternalMcpProxyApp`: Resolves `server_id` in `TunnelContext.mcp_servers` (`404` if unknown), strips client auth headers, injects Worker-side configured headers and secrets via `credential_key`, and streams `POST`/`GET`/`DELETE` responses unbuffered.
  - `ArtifactsProxyApp`: Scopes `POST /artifacts/upload`, `GET /artifacts/download?uri=...`, and `GET /artifacts/{artifact_id}` strictly to `(TunnelContext.namespace, TunnelContext.resource_group_id)`, supporting both `artifact://` URIs on `LocalFsArtifactStore` and safe host-customized `<scheme>://<opaque-id>` URIs on custom `ArtifactStore` plugins, aborting without persistence on premature `http.disconnect`, and requesting `accept-encoding: identity` / omitting stale `content-length` on encoded remote downloads.

---

## 2. Data Models and Storage Invariants

- **Credential-Free `MachineHandle` / `machine_ref` (v1 JSON)**: Serializes strictly `{v: 1, profile_id, sandbox_ref, local_layout, connection_endpoint}` without credentials. Ephemeral provider secrets live solely in Worker memory (`MachineBackendProfile`, `TunnelContext.ephemeral_credentials`, redacted in `repr`). Per-machine `spec.profile` overrides are scoped strictly to `machine_id` and evicted on `destroy()`.
- **Portable Snapshot Containment & Hygiene**:
  - Capture strictly excludes `/var/lib/voltagent/harness-sessions/*`, `harness-sessions/*`, `oar-sessions/*`, `tunnels/*`, special files, and directory symlinks pointing outside the source root.
  - Restore executes an upfront canonical-path virtual filesystem validation pass across all archive members—followed by a final re-validation of all recorded symlinks against the completed virtual state—rejecting absolute paths, `..`, backslashes, NUL bytes, special files, escaping or cyclic symlinks (including chained, duplicate-name, and forward-referenced symlinks), escaping hardlinks, hardlinks to symlinks, and byte/member-count caps with zero disk writes on failure.

---

## 3. Lifecycles and Externally Observable Behavior

- **Machine & Local `voltagent-transportd` Lifecycle**:
  - `create()` waits for lifecycle sandboxes to reach `"running"` within `readiness_timeout_seconds` (starting stopped Docker containers and issuing compensating `delete()` on failure/timeout); `exec()` transparently starts stopped sandboxes (retrying once on `ConflictError`); `destroy()` stops any managed local `voltagent-transportd`, removes owned local directories (including out-of-root `harness-sessions`), and polls `inspect() -> NotFoundError` for lifecycle backends.
  - `local_uds` defaults to ephemeral loopback ports (`control_port=0`), spawns `voltagent-transportd` with `stdout=DEVNULL` and a `0600` per-machine stderr log file (preventing pipe-buffer deadlock), validates `--oar-sessions-root` strictly outside `$HOME`, and confirms readiness via `/healthz`, authenticated control-plane access with its own `control_token`, and process liveness so foreign daemons on colliding ports cannot be falsely attached.
- **Keep-Awake Lifecycle**:
  - Caps `awake_until = now + min(requested_ttl, max_keep_awake_seconds)`. Unsupported or `"never"`-sleeping backends return `supported=False` with no background task; `requested_ttl <= 0` cancels active leases. Per-`machine_id` locking and a `_closed` flag serialize concurrent `keep_awake()`/`cancel()`/`aclose()` calls so background heartbeat tasks are never orphaned; heartbeats run only for `native_idle_ttl=True` backends (or explicit opt-in) and stop on expiry, cancellation, or `MachineLostError`.
- **Reverse-H2 Tunnel & Flow-Control Lifecycle**:
  - Reconnects automatically on transient disconnects with bounded exponential backoff up to `reconnect_grace_seconds` (30s) while stopping immediately on permanent `401`/`403`/`404` rejections and surfacing terminal errors to waiters.
  - Tracks per-stream `unacked_flow_len` atomically under `io_lock`, replenishing the HTTP/2 connection inbound window on normal consumption, unread rejected request bodies, `StreamReset` (including cancellation during contended `io_lock`), and post-finish `DATA` frames. Mid-flight tunnel drops cancel active Worker ASGI tasks and return `502 tunnel_disconnected` without automatic transport retries.
