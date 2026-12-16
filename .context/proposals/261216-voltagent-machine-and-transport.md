# Proposal: VoltAgent Machine Runtime, OpenSOL Integration, and Reverse-H2 Transport (N5)

## 1. Scope and File Ownership

This proposal specifies Wave 2 / Node N5 (`voltagent-machine-and-transport`) inside `apps/voltagent/server`, implementing:

1. **Machine Runtime, OpenSOL Integration, `transportd` Control Client, Portable Snapshots, and Bounded Keep-Awake** under `apps/voltagent/server/src/voltagent/machine/`.
2. **Worker-Side Reverse-H2 Server and ASGI Transport Router** (`/llm/*`, `/mcp/runtime`, `/mcp/ext/{server_id}`, `/artifacts/*`, `/host/*`) under `apps/voltagent/server/src/voltagent/transport/`.

File ownership is strictly bounded to:
- `apps/voltagent/server/src/voltagent/machine/**`
- `apps/voltagent/server/src/voltagent/transport/**`
- `apps/voltagent/server/tests/test_machine_*.py`
- `apps/voltagent/server/tests/test_transport_*.py`

Existing Wave 1 modules (`voltagent.storage`, `voltagent.spi`, `apps/voltagent/transportd`) are consumed strictly through their public contracts without modification.

---

## 2. Part A: Machine Runtime (`voltagent.machine`)

### 2.1 Module Layout

- `machine/backend.py`: Typed error hierarchy, static capability metadata, data models (`MachineBackendProfile`, `MachineHandle`, `MachineCreateSpec`, `MachineInspectResult`, `ExecResult`, `FileEntry`, `ControlEndpoint`), `MachineBackend` async protocol, and `SnapshotBackend` async protocol.
- `machine/registry.py`: Pluggable `MachineBackendRegistry` mapping `backend_type -> MachineBackend` with `create_default_registry()` registering all 6 OpenSOL backend kinds.
- `machine/opensol_backend.py`: `OpenSolMachineBackend` covering all 6 OpenSOL backend kinds (`local`, `docker`, `e2b`, `openshell`, `agent-sandbox`, `ssh`), lazy `opensol` Python SDK integration, built-in `local` subprocess/workspace and `docker` CLI fallback adapters when `opensol` is not installed, and `voltagent-transportd` bootstrap + dial-mode resolution.
- `machine/transportd_client.py`: Async `httpx` client (`TransportdControlClient`) speaking N2's Go `voltagent-transportd` Forward Control Plane (`/healthz`, `/v1/tunnels`, `/v1/files/*`, `/v1/oar/sessions/*`).
- `machine/snapshots.py`: `PortableSnapshotBackend` (`tar.zst` archive/restore backed by `ArtifactStore` with strict harness-session exclusions and path-escape validation).
- `machine/keepalive.py`: `KeepAwakeManager` enforcing capped `awake_until` windows and periodic backend `keep_alive` heartbeats.
- `machine/__init__.py`: Public exports for Wave 3 (`worker`, `loop`, `gateway`).

### 2.2 Errors, Types, and `MachineBackend` Protocol (`machine/backend.py`)

#### Error Hierarchy
All machine errors inherit from `MachineError(Exception)` carrying `code: str`, `message: str`, and optional `details: dict[str, Any]`:
- `MachineError`: base error (`code="machine_error"`).
- `MachineLostError(MachineError)`: honest unrecoverable disappearance (`code="machine_lost"`, LD-7), raised when an underlying instance is unilaterally purged/missing (`NotFoundError`) or enters a terminal dead state (`failed`, `completed`). Never silently recreates a blank machine.
- `MachineUnavailableError(MachineError)`: transient connectivity, timeout, permission, conflict, or startup failure (`code="machine_unavailable"`). Never misclassified as `MachineLostError`.
- `MachineConfigError(MachineError)`: invalid backend configuration, unsupported dial mode, or missing required profile fields (`code="machine_config_error"`).
- `SnapshotError(MachineError)`: archive/restore error, path traversal / symlink escape rejection, or artifact transfer failure (`code="snapshot_error"`).
- `TransportdError(MachineError)`: HTTP error returned by `voltagent-transportd` carrying `status_code: int`, `code: str`, and `message: str`.

#### Capability Metadata & Literals
- `SleepBehavior = Literal["never", "ephemeral", "hibernate_on_idle"]` (LD-7 static backend capability; no fake runtime sleep detection).
  - Projection from OpenSOL `SandboxCapabilities["stop"]`:
    - `stop is None` -> `"never"` (`local`, `ssh`)
    - `stop["preserves_memory"] is True` -> `"hibernate_on_idle"` (`e2b`)
    - `stop["preserves_memory"] is False` -> `"ephemeral"` (`docker`, `openshell`, `agent-sandbox`)
- `TransportDialMode = Literal["none", "local_uds", "docker_net", "e2b_port", "openshell_expose", "k8s_service", "ssh_forward"]`
- `OpenSolBackendKind = Literal["local", "docker", "e2b", "openshell", "agent-sandbox", "ssh"]`
- `MachineBackendCapabilities` (frozen dataclass):
  - `backend_type: str`
  - `sleep_behavior: SleepBehavior`
  - `supported_dial_modes: tuple[TransportDialMode, ...]`
  - `supports_native_snapshot: bool = False`
  - `supports_keep_awake: bool = True`
  - `native_idle_ttl: bool = False`
  - `default_idle_sleep_seconds: int | None = None`
  - `max_keep_awake_seconds: int = 3600`

#### Core Data Models (all frozen dataclasses)
- `MachineBackendProfile`: single ephemeral in-memory carrier of provider configuration and transport settings (never persisted to VoltAgent DB):
  - `profile_id: str`
  - `backend: OpenSolBackendKind`
  - `backend_config: Mapping[str, Any]` (`repr=False`)
  - `default_sandbox_spec: Mapping[str, Any]` (`repr=False`)
  - `transport_dial_mode: TransportDialMode = "none"`
  - `control_port: int = 8780`
  - `control_token: str | None = field(default=None, repr=False)`
  - `files_mode: Literal["rw", "ro"] = "rw"`
  - `local_root: str | None = None`
  - `oar_sessions_root: str | None = None`
  - `transportd_binary: str = "voltagent-transportd"`
  - `oar_runner_cmd: str = "voltagent-oar-runner"`
  - `oar_landlock: bool = True`
  - `readiness_timeout_seconds: float = 30.0`
  - `max_keep_awake_seconds: int = 3600`
- `MachineCreateSpec`: creation identity and optional overrides:
  - `machine_id: str`, `namespace: str`, `resource_group_id: str`, `backend_type: str`
  - `profile: MachineBackendProfile | None = None`
  - `sandbox_spec: Mapping[str, Any]` (per-create overrides merged over `profile.default_sandbox_spec`, `repr=False`)
  - `snapshot_ref: str | None = None`
  - `labels: Mapping[str, str]`
- `MachineHandle`: credential-free resource identity matching Design 07 §2.1 `machine_ref` v1 schema:
  - `machine_id: str`, `backend_type: str`, `namespace: str`, `resource_group_id: str`
  - `profile_id: str | None = None`
  - `sandbox_id: str | None = None` (serializes as `sandbox_ref: {"backend": ..., "id": ...}`)
  - `local_layout: Mapping[str, str] | None = None` (`root_dir`, `home_dir`, `workspace_dir`, `runtime_dir`, `oar_sessions_root`)
  - `connection_endpoint: str | None = None`
  - `to_machine_ref() -> str` / `from_machine_ref(raw: str, *, machine_id: str, backend_type: str, namespace: str, resource_group_id: str) -> MachineHandle`: deterministic versioned JSON (`{"v": 1, "profile_id": ..., "sandbox_ref": ..., "local_layout": ..., "connection_endpoint": ...}`), guaranteed credential-free.
- `MachineInspectResult`: `machine_id: str`, `backend_type: str`, `state: str` (backend-reported lifecycle status such as `"running"` or `"stopped"`, never synthesized as fake sleep), `metadata: Mapping[str, Any]`.
- `ExecResult`: `exit_code: int`, `stdout: bytes`, `stderr: bytes`, `timed_out: bool = False`, `truncated: bool = False`.
- `FileEntry`: `name: str`, `path: str`, `is_dir: bool`, `size: int`, `mode: str`, `mod_time: str`.
- `ControlEndpoint`: `control_url: str`, `control_token: str` (`repr=False`), `dial_mode: TransportDialMode`, `proxy_uds: str | None = None`, `extra_headers: Mapping[str, str]` (`repr=False`), `host_override: str | None = None`. Helper `tunnel_stream_ws_url(tunnel_id: str) -> str` derives `ws(s)://.../v1/tunnels/{tunnel_id}/stream`.

#### `MachineBackend` Protocol
```python
@runtime_checkable
class MachineBackend(Protocol):
    @property
    def backend_type(self) -> str: ...
    def capabilities(self) -> MachineBackendCapabilities: ...
    async def create(self, spec: MachineCreateSpec) -> MachineHandle: ...
    async def inspect(self, handle: MachineHandle) -> MachineInspectResult: ...
    async def exec(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes = b"",
        timeout_seconds: float | None = None,
        shell: bool = False,
        max_output_bytes: int = 1_048_576,
    ) -> ExecResult: ...
    async def keep_alive(
        self,
        handle: MachineHandle,
        *,
        ttl_seconds: int | None = None,
    ) -> None: ...
    async def get_control_endpoint(
        self,
        handle: MachineHandle,
        *,
        dial_mode: TransportDialMode | None = None,
    ) -> ControlEndpoint: ...
    async def destroy(self, handle: MachineHandle) -> None: ...
```

### 2.3 `MachineBackendRegistry` (`machine/registry.py`)

- `register(backend: MachineBackend, *, replace: bool = False) -> None`
- `get(backend_type: str) -> MachineBackend` (raises `MachineConfigError` if unknown)
- `list_capabilities() -> dict[str, MachineBackendCapabilities]`
- `registered_types() -> tuple[str, ...]`
- `create_default_registry(...) -> MachineBackendRegistry`: registers `OpenSolMachineBackend` instances for all 6 OpenSOL backend kinds (`local`, `docker`, `e2b`, `openshell`, `agent-sandbox`, `ssh`).

### 2.4 `OpenSolMachineBackend` (`machine/opensol_backend.py`)

#### Runtime Selection
- Accepts `backend_kind: OpenSolBackendKind`, optional default `profile: MachineBackendProfile | None`, optional `opensol_module: Any | None` (for test injection), and `prefer_opensol: bool = True`.
- When `prefer_opensol` is `True`, resolves `opensol_module` if supplied or lazily imports `opensol` via `importlib.import_module("opensol")`.
- Whenever `opensol` is available, all 6 backends execute through `opensol`'s async SDK (`AsyncBackend`, `AsyncSandboxManager`, `AsyncConnection`, `SandboxRef`, concrete `*Config` and `*SandboxSpec`).
- When `opensol` is unavailable (or `prefer_opensol=False`), `local` and `docker` use built-in production-safe adapters (isolated local workspace + subprocess execution, and `docker` CLI lifecycle/exec), while remote cloud/cluster backends (`e2b`, `openshell`, `agent-sandbox`, `ssh`) fail fast with `MachineUnavailableError`.

#### OpenSOL SDK Mapping
- Builds concrete provider `BackendConfig` (`LocalConfig`, `DockerConfig`, `E2bConfig`, `OpenShellConfig`, `AgentSandboxConfig`, `SshConfig`) and `SandboxSpec` (`DockerSandboxSpec`, `E2bSandboxSpec`, `AgentSandboxSpec`, `OpenShellSandboxSpec`) carrying audit labels `voltagent.namespace`, `voltagent.rg_id`, `voltagent.machine_id`.
- `create`: creates lifecycle sandboxes via `AsyncSandboxManager(backend).create(spec)`, calls `await sandbox.start()` for `docker` (OpenSOL creates stopped containers), and polls `sandbox.inspect()` until `state == "running"` within `readiness_timeout_seconds`. Terminal `failed`/`completed` states trigger compensating `delete()` and raise `MachineUnavailableError`. For `local`, allocates `<local_root>/<namespace>/<machine_id>/{home,workspace,runtime}` (`0700`). For `ssh`, binds the handle to the destination host.
- `inspect`: binds `manager.get(SandboxRef(backend, id))` and calls `inspect()`. Maps `opensol.NotFoundError` or `info.state in {"failed", "completed"}` to `MachineLostError`. Maps `PermissionError`, `TransportError`, `TimeoutError`, and `ConflictError` to `MachineUnavailableError`.
- `exec`: inspects and transparently starts stopped lifecycle sandboxes (retrying once on `ConflictError` race with Idle Stopper), then executes via `AsyncConnection(backend, target=ref)` (or `SandboxdConfig` for `agent-sandbox`) with bounded output capping (`max_output_bytes`).
- `keep_alive`: validates reachability; for `e2b`, invokes `set_timeout` if exposed on the sandbox, otherwise refreshes via `start()` (Design 07 Gap G1).
- `stop_idle(handle)`: helper for Generalized Worker Idle Stopper on backends with `sleep_behavior == "ephemeral"` and `native_idle_ttl is False` (`docker`, `openshell`, `agent-sandbox`), calling `sandbox.stop()`.
- `destroy`: stops any locally managed `voltagent-transportd` process, deletes lifecycle sandboxes via `sandbox.delete()` (treating `NotFoundError` as idempotent success), and removes local directories for `local`.

#### Built-In Local & Docker Adapters
- **`local`**: allocates isolated `(home_dir, workspace_dir, runtime_dir)` under `local_root / namespace / machine_id` (`0700`); `exec` runs `asyncio.create_subprocess_exec` (or `/bin/sh -c`) inside `workspace_dir` with `HOME=home_dir`, isolated process group (`start_new_session=True`), bounded output capture, and `SIGTERM -> SIGKILL` process-group teardown on timeout/cancel; `inspect` raises `MachineLostError` if `workspace_dir` is gone; `destroy` stops managed `transportd` and removes the machine directory.
- **`docker` CLI**: runs `docker create` (with audit labels), `docker start`, `docker inspect`, `docker exec`, `docker stop`, and `docker rm -f`, mapping missing or dead containers to `MachineLostError`.

#### `voltagent-transportd` Bootstrap & Dial Modes
- Supported dial modes per backend: `local -> ("none", "local_uds")`, `docker -> ("none", "docker_net")`, `e2b -> ("none", "e2b_port")`, `openshell -> ("none", "openshell_expose")`, `agent-sandbox -> ("none", "k8s_service")`, `ssh -> ("none", "ssh_forward")`.
- `get_control_endpoint(handle, dial_mode=None)`:
  - Resolves effective dial mode (`dial_mode` override or `profile.transport_dial_mode`), rejecting `"none"` or unsupported modes with `MachineConfigError`.
  - For `local_uds`: lazily spawns `voltagent-transportd` passing N2's exact CLI flags: `--control-token`, `--control-listen`, `--proxy-listen`, `--proxy-uds`, `--files-root`, `--files-mode`, `--oar-sessions-root` (resolved strictly outside `$HOME` per N2 startup validation), `--runtime-dir`, `--oar-runner-cmd`, and `--oar-landlock`. Polls `GET /healthz` until `200 {"status":"ok"}` within startup timeout, cleaning up on failure, `destroy()`, or `aclose()`.
  - For `docker_net`, `e2b_port`, `openshell_expose`, `k8s_service`, `ssh_forward`: constructs the dial URL per Design 07 §3.1 (`http://<ip>:<port>`, `https://<port>-<sandbox_id>.<sandbox_domain>`, exposed endpoint, `http(s)://<cr>.<ns>.svc.cluster.local:<port>`, `http://127.0.0.1:<port>`) with the profile's ephemeral `control_token`.

### 2.5 `TransportdControlClient` (`machine/transportd_client.py`)

Async `httpx` client using `ManagedAsyncClient` (`voltagent.spi.plumbing`) with `Authorization: Bearer <control_token>` on all `/v1/*` endpoints and unauthenticated `GET /healthz`:
- `healthz() -> bool` (`GET /healthz`)
- `create_tunnel(*, thread_id: str = "", machine_id: str = "") -> TunnelDescriptor` (`POST /v1/tunnels`)
- `delete_tunnel(tunnel_id: str) -> bool` (`DELETE /v1/tunnels/{tunnel_id}`)
- `list_files(path: str = ".") -> list[FileEntry]` (`GET /v1/files/list`)
- `read_file(path: str, *, offset: int = 0, limit: int | None = None) -> bytes` (`GET /v1/files/read`)
- `write_file(path: str, data: bytes, *, mkdir: bool = False) -> FileWriteResult` (`PUT /v1/files/write`)
- `upload_file(path: str | None, data: bytes | AsyncIterator[bytes], *, filename: str | None = None, mkdir: bool = False, multipart: bool = True) -> FileWriteResult` (`POST /v1/files/upload`)
- `download_file(path: str) -> AsyncIterator[bytes]` (`GET /v1/files/download`, streaming chunks)
- `create_oar_session(*, thread_id: str, tunnel_id: str, oar_runtime: str = "", harness_session_id: str = "", cwd: str = "", env: Mapping[str, str] | None = None) -> OarSessionDescriptor` (`POST /v1/oar/sessions`)
- `oar_prompt(session_id: str, payload: Mapping[str, Any]) -> bool` (`POST /v1/oar/sessions/{id}/prompt`)
- `oar_steer(session_id: str, payload: Mapping[str, Any]) -> bool` (`POST /v1/oar/sessions/{id}/steer`)
- `oar_compact(session_id: str, payload: Mapping[str, Any] | None = None) -> bool` (`POST /v1/oar/sessions/{id}/compact`)
- `oar_abort(session_id: str) -> bool` (`POST /v1/oar/sessions/{id}/abort`)
- `stream_oar_events(session_id: str, *, after_seq: int | None = None, last_event_id: str | None = None) -> AsyncIterator[OarEvent]` (`GET /v1/oar/sessions/{id}/events`, honoring `after_seq` / `Last-Event-ID`, ignoring `: keepalive` comments, yielding terminal `session_closed` before clean EOF)
- `delete_oar_session(session_id: str, *, cleanup: bool = False) -> bool` (`DELETE /v1/oar/sessions/{id}`)
- `aclose() -> None` + async context manager.

### 2.6 `PortableSnapshotBackend` & `KeepAwakeManager` (`machine/snapshots.py`, `machine/keepalive.py`)

#### `PortableSnapshotBackend`
- Archives a source directory into a `tar.zst` blob using `zstandard` + `tarfile`, and restores it safely via `anyio.to_thread.run_sync`.
- **Archive exclusions**: strictly skips `/var/lib/voltagent/harness-sessions` (and relative `var/lib/voltagent/harness-sessions/*` or `harness-sessions/*`), `tunnels/*` token directories, special files (devices/FIFOs/sockets), and optional caller exclude prefixes.
- **Restore safety invariants**: validates every tar member BEFORE writing to disk:
  - Rejects absolute paths (`/`), empty/NUL names, `..` traversal segments, and device/FIFO/character/block members.
  - Rejects symlinks and hardlinks whose targets are absolute or resolve outside the destination root.
  - Verifies no intermediate path component traverses through a symlink escaping the destination root.
  - Raises `SnapshotError` immediately on violation without writing escaped files.
- **ArtifactStore persistence**: writes/reads immutable blobs through `ArtifactStore` (using `LocalFsArtifactStore.write_blob`/`read_blob` directly when given a `LocalFsArtifactStore` without an HTTP blob server, or `issue_upload_url` + `httpx` PUT / `issue_download_url` + `httpx` GET via `ManagedAsyncClient` for remote/S3 stores).

#### `KeepAwakeManager`
- Computes `awake_until = now + timedelta(seconds=min(requested_ttl, cap))` where `cap = min(max_keep_awake_seconds, backend.capabilities().max_keep_awake_seconds)`.
- For non-sleeping/unsupported backends (`sleep_behavior == "never"` or `not supports_keep_awake`), returns `KeepAwakeState(supported=False, awake_until=None, ...)` without spawning background tasks.
- Passing `requested_ttl <= 0` cancels any active lease/heartbeat for `machine_id` and returns `awake_until=None`.
- For `native_idle_ttl=True` backends (or when `enable_heartbeat=True` is explicitly requested), invokes `backend.keep_alive(handle, ttl_seconds=remaining)` immediately and runs a background heartbeat task until `awake_until` expires, cancelled cleanly on replacement, cancellation, or `aclose()`. For `native_idle_ttl=False` backends (`docker`, `openshell`, `agent-sandbox`), performs one initial `keep_alive` validation and relies on `awake_until` for the Generalized Worker Idle Stopper without spawning unnecessary long-lived heartbeat tasks.

---

## 3. Part B: Worker Reverse-H2 Server & ASGI Transport Router (`voltagent.transport`)

### 3.1 Module Layout

- `transport/context.py`: Immutable `TunnelContext`, `ToolPolicyDecision`, `ExternalMcpServerConfig`, `TUNNEL_SCOPE_KEY = "voltagent.tunnel"`, and `get_tunnel_context(scope)`.
- `transport/reverse_h2.py`: `TunnelDialConfig` and `ReverseH2TunnelClient` (outbound binary WS dialer running `h2` HTTP/2 server over WS frames, multiplexing concurrent ASGI streams with flow-control backpressure and reconnect within grace window).
- `transport/router.py`: `DoubleDecodeTraversalMiddleware` and `TransportRouter` ASGI app dispatching `/llm/*`, `/mcp/runtime`, `/mcp/ext/{server_id}`, `/artifacts/*`, `/host/*`.
- `transport/llm_proxy.py`: Worker-side `/llm/*` unbuffered HTTP/SSE reverse proxy for OpenAI, Anthropic, and Gemini over `ManagedAsyncClient`, stripping client auth headers and injecting ephemeral credentials.
- `transport/runtime_mcp.py`: `/mcp/runtime` Streamable HTTP JSON-RPC 2.0 MCP server with `RuntimeToolExecutor` protocol, generic callable-backed `DefaultRuntimeToolExecutor`, standard/policy-gated tool catalog, and fail-closed policy enforcement (`allow` | `deny` | `require_approval`).
- `transport/ext_mcp.py`: `/mcp/ext/{server_id}` zero-secrets upstream MCP forwarding proxy.
- `transport/artifacts_proxy.py`: `/artifacts/*` namespace/resource-group-scoped streaming `ArtifactStore` proxy.
- `transport/__init__.py`: Public exports for Wave 3.

### 3.2 `TunnelContext` (`transport/context.py`)

Frozen dataclass injected into ASGI `scope["voltagent.tunnel"]`:
- `tunnel_id: str`
- `namespace: str`
- `resource_group_id: str`
- `thread_id: str`
- `machine_id: str`
- `turn_id: str | None = None`
- `fencing_token: int = 0`
- `runtime_config: Mapping[str, Any]`
- `ephemeral_credentials: Mapping[str, Any]` (`repr=False`)
- `tool_policies: Mapping[str, ToolPolicyDecision]` (`Literal["allow", "deny", "require_approval"]`)
- `mcp_servers: Mapping[str, ExternalMcpServerConfig]`
- `capabilities: Mapping[str, Any]`

`ExternalMcpServerConfig` (frozen dataclass): `server_id`, `url`, `headers: Mapping[str, str]` (`repr=False`), `credential_key: str | None = None`, `timeout_seconds: float = 60.0`.

### 3.3 Worker Reverse-H2 Server (`transport/reverse_h2.py`)

- **`TunnelDialConfig`**: `ws_url`, `control_token` (`repr=False`), `host_override: str | None = None`, `extra_headers: Mapping[str, str]` (`repr=False`), `ssl_context: ssl.SSLContext | None = None`, `use_env_proxy: bool = False`, `ping_interval: float = 20.0`, `ping_timeout: float = 10.0`, `max_concurrent_streams: int = 64`, `reconnect_grace_seconds: float = 30.0`, `reconnect_initial_backoff: float = 0.1`, `reconnect_max_backoff: float = 2.0`.
- **`ReverseH2TunnelClient`**:
  - Connects outbound using `websockets.asyncio.client.connect(..., compression=None, additional_headers={"Authorization": f"Bearer {control_token}", ...}, proxy=True if use_env_proxy else None, max_size=None)`.
  - Instantiates `h2.connection.H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))`, updates `MAX_CONCURRENT_STREAMS` and `ENABLE_PUSH=0`, and flushes server preface frames over binary WS.
  - **Stream lifecycle**:
    - `RequestReceived`: constructs ASGI HTTP scope (`type="http"`, `http_version="2"`, raw_path + decoded path + query_string, sanitized lowercase headers with `authorization`/`x-tunnel-token`/`x-forwarded-*`/`proxy-*`/hop-by-hop removed and `host` set to `voltagent-transport.internal`, `scope["voltagent.tunnel"] = tunnel_context`) and launches a per-stream `asyncio.Task` running `asgi_app(scope, receive, send)`.
    - `DataReceived`: enqueues chunk into bounded per-stream receive queue and acknowledges flow-controlled length via `acknowledge_received_data`, flushing `WINDOW_UPDATE`.
    - `StreamEnded`: closes the stream's request body (`more_body=False`).
    - `send(http.response.start)`: sends H2 response headers immediately and flushes WS.
    - `send(http.response.body)`: chunks outbound payload against `min(conn.local_flow_control_window(stream_id), conn.max_outbound_frame_size)`, awaiting a per-stream `WindowUpdated` event whenever the window hits `0`, and flushes every chunk immediately over WS so SSE and streaming MCP responses suffer zero buffering.
    - `StreamReset`: marks stream disconnected, wakes any blocked window waiter, and cancels the stream task.
    - `ConnectionTerminated` / WS close: cancels all active stream tasks cleanly.
  - **Reconnect loop**: while not explicitly closed via `aclose()`, reconnects automatically on unexpected WS drop with bounded exponential backoff up to `reconnect_grace_seconds` (30s). Permanent handshake rejections (`401`, `403`, `404` — tunnel deleted or expired) stop the reconnect loop immediately.

### 3.4 Security Gate & ASGI Transport Router (`transport/router.py`)

#### `DoubleDecodeTraversalMiddleware`
Runs before routing on every ASGI HTTP request:
- Inspects both `scope["raw_path"]` and `scope["path"]`.
- Rejects immediately (`400` for NUL/malformed, `403` for traversal) if the raw path or iterative `urllib.parse.unquote` passes (up to 3 passes) contain:
  - NUL byte (`\x00`), backslash (`\`), or encoded backslash (`%5c` / `%255c`)
  - Encoded slash (`%2f` / `%252f`) or encoded dot (`%2e` / `%252e`) in path segments
  - Any `..` path segment before or after decoding.

#### `TransportRouter`
Dispatches strictly by prefix (returning `404` JSON error for unregistered paths):
- `/llm/` -> `LlmProxyApp`
- `/mcp/runtime` (exact or trailing slash) -> `RuntimeMcpApp`
- `/mcp/ext/{server_id}` (and subpaths) -> `ExternalMcpProxyApp`
- `/artifacts/` -> `ArtifactsProxyApp`
- `/host/` -> mounted `host_asgi_app` (stripping `/host` into `root_path`), or `404` if none is registered.

### 3.5 Route Handlers

#### `/llm/*` (`transport/llm_proxy.py`)
- Single-path unbuffered HTTP/SSE reverse proxy over `ManagedAsyncClient` (accepting optional injected `httpx.AsyncClient` for tests or custom upstream transports).
- Resolves provider family from prefix: `/llm/openai/...`, `/llm/anthropic/...`, `/llm/gemini/...` (and `/llm/google/...`). Unknown provider -> `404`.
- Strips all client-supplied auth headers (`authorization`, `x-api-key`, `x-goog-api-key`, `x-tunnel-token`).
- Resolves provider base URL from `TunnelContext.runtime_config` (falling back to standard provider URLs) and ephemeral API key strictly from `TunnelContext.ephemeral_credentials` (fail-closed `503` if missing).
- Injects provider-specific auth header (`Authorization: Bearer <key>` for OpenAI, `x-api-key` + `anthropic-version` for Anthropic, `x-goog-api-key` for Gemini) and streams upstream status, headers, and chunks back immediately with zero buffering. Enforces configurable request body cap (default 16 MiB).

#### `/mcp/runtime` (`transport/runtime_mcp.py`)
- Completely decoupled from `voltagent.machine` imports.
- Streamable HTTP JSON-RPC 2.0 endpoint:
  - `POST /mcp/runtime`: handles `initialize` (issues `Mcp-Session-Id`), `notifications/initialized` (`202`), `ping`, `tools/list`, `tools/call` (returning `application/json` or `text/event-stream` as negotiated; enforces configurable 4 MiB body cap).
  - `GET /mcp/runtime`: SSE notification stream emitting `: keepalive\n\n` heartbeats until disconnect.
  - `DELETE /mcp/runtime`: removes the active `Mcp-Session-Id` in memory (`204`).
- **Standard Tools** (default policy `"allow"`):
  - `deliver_draft`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`, `list_attached_machines`, `machine_keep_awake`, `create_snapshot`, `request_user_approval`.
- **Policy-Gated Tools** (fail-closed default policy `"deny"` unless overridden in `TunnelContext.tool_policies`):
  - `create_machine`, `attach_machine`, `detach_machine`, `retire_machine`, `update_channel_members`, `send_to_channel`.
- Policy enforcement before invoking `RuntimeToolExecutor`:
  - `"deny"` -> MCP `CallToolResult(isError=True)` carrying `{"error": "policy_denied", "tool_name": ...}`.
  - `"require_approval"` -> calls `executor.request_approval(ctx, tool_name, arguments)` and returns closed MCP `CallToolResult` `{"status": "pending_approval", "action_id": ..., "tool_name": ...}`. Fails closed with `isError=True` (`"approval_handler_unavailable"`) if no approval handler is configured rather than fabricating a fake persisted action.
  - `"allow"` -> calls `executor.call_tool(ctx, tool_name, arguments)`.
- `RuntimeToolExecutor` Protocol + thin generic callable-registry `DefaultRuntimeToolExecutor` accepting tool handlers and an optional approval callback so Wave 3 N8 binds real storage/egress/machine handlers without replacing the transport layer.

#### `/mcp/ext/{server_id}` (`transport/ext_mcp.py`)
- Looks up `server_id` in `TunnelContext.mcp_servers`; returns `404` JSON error if unknown.
- Strips client auth and forwarding headers; injects server-configured headers and any secret referenced by `credential_key` from `TunnelContext.ephemeral_credentials`.
- Streams `POST`, `GET` (SSE), and `DELETE` requests to the upstream MCP URL via `ManagedAsyncClient` with zero buffering.

#### `/artifacts/*` (`transport/artifacts_proxy.py`)
- Strictly binds every operation to `(TunnelContext.namespace, TunnelContext.resource_group_id)`.
- `POST /artifacts/upload` (query params `filename`, `mime`): stores payload immutably via `ArtifactStore` (direct `LocalFsArtifactStore.write_blob` or `issue_upload_url` + HTTP PUT), returning `201 {"artifact_uri", "size", "sha256", "filename", "mime"}`.
- `GET /artifacts/download?uri=<artifact_uri>` (and `GET /artifacts/{artifact_id}` convenience normalization to `artifact://{artifact_id}`): reads strictly within `TunnelContext.namespace` (returning `404` for missing or cross-namespace artifacts) and streams bytes back with `Content-Type` and `Content-Length`.

---

## 4. Exported Public Surface for Wave 3 (N8)

- **`voltagent.machine`**: `MachineBackend`, `MachineBackendCapabilities`, `MachineBackendProfile`, `MachineBackendRegistry`, `MachineCreateSpec`, `MachineHandle`, `MachineInspectResult`, `ExecResult`, `FileEntry`, `ControlEndpoint`, `SleepBehavior`, `TransportDialMode`, `OpenSolBackendKind`, `OpenSolMachineBackend`, `create_default_registry`, `TransportdControlClient`, `TunnelDescriptor`, `FileWriteResult`, `OarSessionDescriptor`, `OarEvent`, `SnapshotBackend`, `SnapshotMetadata`, `PortableSnapshotBackend`, `KeepAwakeManager`, `KeepAwakeState`, `MachineError`, `MachineLostError`, `MachineUnavailableError`, `MachineConfigError`, `SnapshotError`, `TransportdError`.
- **`voltagent.transport`**: `TunnelContext`, `ToolPolicyDecision`, `ExternalMcpServerConfig`, `TUNNEL_SCOPE_KEY`, `get_tunnel_context`, `TunnelDialConfig`, `ReverseH2TunnelClient`, `DoubleDecodeTraversalMiddleware`, `TransportRouter`, `LlmProxyApp`, `RuntimeMcpApp`, `RuntimeToolExecutor`, `DefaultRuntimeToolExecutor`, `STANDARD_RUNTIME_TOOLS`, `POLICY_GATED_RUNTIME_TOOLS`, `ExternalMcpProxyApp`, `ArtifactsProxyApp`.
