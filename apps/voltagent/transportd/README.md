# `apps/voltagent/transportd` — Machine-Side Reverse-H2 Transport Daemon (Go)

Standalone `CGO_ENABLED=0` static **Go** daemon (`voltagent-transportd`, **Go 1.25+**) running inside a VoltAgent `Machine`, implementing [design/voltagent/06-transport-mcp-and-oar.md](../../../design/voltagent/06-transport-mcp-and-oar.md) (§1, §2.1, §3) and [design/voltagent/07-machine-opensol-and-transport.md](../../../design/voltagent/07-machine-opensol-and-transport.md) (§3).

## Package Layout

- `cmd/voltagent-transportd/`: CLI flag/environment configuration, Bearer-authenticated Forward Control Plane wiring, and ordered `SIGINT`/`SIGTERM` graceful shutdown.
- `internal/tunnel/`: `/v1/tunnels` CRUD, 128-bit hex `tunnel_id` + 256-bit CSPRNG `tunnel_token` (indexed only by SHA-256 `byTokenHash`, written atomically `0600` to disk), Reverse-H2-over-WS (`h2c` over `websocket.NetConn`), keepalive pings (`20s`/`10s`), `30s` reconnect grace with generation fencing (`gen++`), `5s` pending wait (`503`), and single-attempt zero-retry dispatch (`502`).
- `internal/proxy/`: Dual Loopback TCP (`127.0.0.1:<port>`) + optional `0600` Unix Domain Socket reverse proxy with fail-closed SHA-256 token auth, unconditional credential/forwarding/hop-by-hop header stripping, and unbuffered streaming (`FlushInterval = -1`, `DisableCompression = true`, `WriteTimeout = 0`, `IdleTimeout = 0`).
- `internal/files/`: Streaming Direct Machine `/v1/files/*` endpoints strictly bounded to `--files-root` via Go 1.25 `os.Root` (`os.OpenRoot`, `os.Root.Rename`, `os.Root.MkdirAll`), with `rw | ro` enforcement.
- `internal/oar/`: Machine-local OAR runner launch/control isolated to `<oar_sessions_root>/<thread_id>` strictly outside `$HOME`, independent Unix process groups (`Setpgid` + idempotent `SIGTERM -> SIGKILL`), NDJSON stdin/stdout + bounded SSE event streaming, and per-spawn thread-locked Linux Landlock scoping.
- `internal/httpx/`: Shared JSON response/error envelope helpers, CSPRNG hex generation, and idempotent `OnceCloseListener`.

**Explicit exclusions**: zero `/v1/jobs/*` endpoints, zero `tmux` integration, zero SQLite job ledgers, zero vendor-specific business routes, and zero unauthenticated fallback paths on either listener (only `GET /healthz` on the control listener is unauthenticated).

## Build & Verification (Go 1.25+)

`internal/files` uses `os.Root.Rename` and `os.Root.MkdirAll` (added in Go 1.25).

```sh
cd apps/voltagent/transportd

# Static analysis
go vet ./...

# Full test suite with race detector
go test -race -count=1 ./...

# Zero-dependency static Linux binary
CGO_ENABLED=0 go build -o /tmp/voltagent-transportd ./cmd/voltagent-transportd
```

Run `voltagent-transportd --help` to inspect CLI flag usage.

## CLI Flags & Environment Variables

CLI flags take precedence over environment variables:

| Flag | Environment Variable | Default | Purpose |
| --- | --- | --- | --- |
| `--control-listen` | `VOLTAGENT_TRANSPORTD_CONTROL_LISTEN` | `127.0.0.1:8780` | Forward control & data-plane HTTP listen address |
| `--control-token` | `VOLTAGENT_TRANSPORTD_CONTROL_TOKEN` | *(required)* | Shared Bearer token protecting all control endpoints except `GET /healthz` |
| `--proxy-listen` | `VOLTAGENT_TRANSPORTD_PROXY_LISTEN` | `127.0.0.1:8781` | Local loopback TCP reverse-proxy listen address (supports `:0`) |
| `--proxy-uds` | `VOLTAGENT_TRANSPORTD_PROXY_UDS` | `""` | Optional Unix domain socket path (`0600`, stale socket cleaned on start, unlinked on shutdown; refuses non-socket paths) |
| `--runtime-dir` | `VOLTAGENT_TRANSPORTD_RUNTIME_DIR` | `/run/voltagent-transportd` | Runtime directory storing `0600` token files (`tunnels/<tunnel_id>/token`) |
| `--files-root` | `VOLTAGENT_TRANSPORTD_FILES_ROOT` | `/workspace` | Root directory bounding `/v1/files/*` via `os.OpenRoot` |
| `--files-mode` | `VOLTAGENT_TRANSPORTD_FILES_MODE` | `rw` | File access mode (`rw` or `ro`) |
| `--oar-sessions-root` | `VOLTAGENT_TRANSPORTD_OAR_SESSIONS_ROOT` | `/var/lib/voltagent/harness-sessions` | Per-`thread_id` OAR state root (must resolve strictly outside `$HOME`) |
| `--oar-runner-cmd` | `VOLTAGENT_TRANSPORTD_OAR_RUNNER_CMD` | `voltagent-oar-runner` | Fixed OAR runner executable (not overridable per HTTP request) |
| `--oar-landlock` | `VOLTAGENT_TRANSPORTD_OAR_LANDLOCK` | `true` | Enable Linux Landlock scoping for OAR child processes when kernel supports it |

**Fail-fast startup validation**: exits non-zero immediately if `--control-token` is empty, `--files-mode` is not `rw|ro`, `--oar-sessions-root` resolves inside or equal to `$HOME` (checked lexically and after symlink resolution), `--files-root` cannot be opened via `os.OpenRoot`, or any listener fails to bind.

## HTTP API & Error Contracts

All JSON errors on both control and proxy planes use `{"error":"<code>","message":"<detail>"}`.

### Forward Control Plane (`--control-listen`)

- `GET /healthz` *(unauthenticated)* -> `200 {"status":"ok"}`. All other methods/paths require `Authorization: Bearer <control_token>` (`crypto/subtle.ConstantTimeCompare`; failure -> `401 unauthorized`).
- **Tunnels**:
  - `POST /v1/tunnels` -> `201 {"tunnel_id","token_file","proxy_url","proxy_uds","created_at"}` (`tunnel_token` is never returned over HTTP).
  - `GET /v1/tunnels/{tunnel_id}/stream` -> binary WebSocket upgrade mounting an `h2c` `http2.ClientConn` (`404 tunnel_not_found` if unknown/closed).
  - `DELETE /v1/tunnels/{tunnel_id}` -> idempotent `200 {"deleted":true,"tunnel_id":"..."}` (revokes `byTokenHash`, tears down WS/H2, deletes `0600` token file).
- **Streaming Files (`/v1/files/*`)**:
  - `GET /v1/files/list?path=<rel>` -> `200 {"path","entries":[...]}` (sorted; `""`, `"."`, `"/"` normalize to `"."`).
  - `GET /v1/files/read?path=<rel>&offset=<int64>&limit=<int64>` -> `200 application/octet-stream` + `X-File-Size`.
  - `PUT /v1/files/write?path=<rel>&mkdir=true|false` -> atomic temp + `os.Root.Rename`, `200 {"path","bytes_written"}`.
  - `POST /v1/files/upload?path=<rel>&mkdir=true|false` -> streaming `multipart/form-data` (`file` part, raw filename validated) or raw body fallback, `201 {"path","bytes_written"}`.
  - `GET /v1/files/download?path=<rel>` -> `200 application/octet-stream` + `Content-Disposition: attachment` + `Content-Length`.
  - Error codes: `400 invalid_path` / `invalid_param` / `is_directory` / `not_a_directory` / `invalid_multipart` / `missing_file_part`, `403 path_escape` / `read_only` / `permission_denied`, `404 not_found`.
- **OAR Control (`/v1/oar/sessions/*`)**:
  - `POST /v1/oar/sessions` -> `201 {"session_id","thread_id","tunnel_id","session_dir","pid","pgid","status","landlock"}`.
  - `POST /v1/oar/sessions/{session_id}/{prompt,steer,compact}` -> `202 {"accepted":true,"session_id":"..."}` (`404 session_not_found`, `409 session_not_running`).
  - `POST /v1/oar/sessions/{session_id}/abort` -> non-blocking best-effort abort frame + `SIGTERM -> SIGKILL` on `-pgid`, `200 {"aborted":true,"session_id":"..."}`.
  - `GET /v1/oar/sessions/{session_id}/events` -> SSE (`text/event-stream`), supports `after_seq` query (takes precedence over `Last-Event-ID`), `15s` `: keepalive` comments, terminal `session_closed` event (`{"type":"session_closed","exit_code":N,"signal":"..."}`) followed by `EOF`.
  - `DELETE /v1/oar/sessions/{session_id}?cleanup=true|false` -> idempotent `200 {"deleted":true,"session_id":"..."}`; preserves `session_dir` by default, deletes only this thread's `session_dir` when `cleanup=true`.

### Dual Local Reverse Proxy (`--proxy-listen` + optional `--proxy-uds`)

- Every request requires `Authorization: Bearer <tunnel_token>` (case-insensitive `Bearer`) or `X-Tunnel-Token: <tunnel_token>`; missing/unknown/revoked tokens fail closed with `401 tunnel_unauthorized`.
- Unconditionally strips `Authorization`, `X-Tunnel-Token`, all `X-Forwarded-*`, RFC hop-by-hop headers (`Connection`, `Connection`-nominated headers, `Upgrade`, `Te`, `Keep-Alive`, `Transfer-Encoding`), and all `Proxy-*` headers; rewrites upstream host to `voltagent-transport.internal`.
- Error mapping: `502 tunnel_disconnected` (in-flight WS/H2 drop, zero auto-retry), `503 tunnel_unavailable` (pending wait timeout), `401 tunnel_unauthorized` (tunnel closed), `502 tunnel_bad_gateway` (other upstream error).

## OAR Runner Protocol & Environment

- **stdin**: single-line NDJSON `{"type":"prompt"|"steer"|"compact"|"abort","payload":...}`.
- **stdout**: single-line NDJSON up to 4 MiB per line (`type` string -> SSE `event: <type>`; JSON without `type` -> `event: message`; non-JSON -> `event: stdout` wrapped in JSON; oversized lines emit `runner_output_truncated` and resume cleanly). Retained in a 512-event FIFO ring.
- **Injected child environment** (inherits only `PATH`, `HOME`, `LANG`, `TERM`; strips and rejects `VOLTAGENT_TRANSPORTD_CONTROL_TOKEN`; authoritative VoltAgent variables override any conflicting caller `env`):
  - `VOLTAGENT_THREAD_ID`, `VOLTAGENT_SESSION_ID`, `VOLTAGENT_OAR_SESSION_DIR`
  - `VOLTAGENT_OAR_RUNTIME` (if set), `VOLTAGENT_HARNESS_SESSION_ID` (if set)
  - `VOLTAGENT_TUNNEL_ID`, `VOLTAGENT_TUNNEL_TOKEN_FILE`
  - `VOLTAGENT_PROXY_URL`, `VOLTAGENT_MCP_BASE_URL`, `VOLTAGENT_MCP_RUNTIME_URL`
  - `OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, `GEMINI_BASE_URL`

## Linux Landlock & Deployment Requirements

- On Linux when `--oar-landlock=true`, each OAR child spawns from a dedicated `runtime.LockOSThread()` goroutine that exits without unlocking so the Go runtime discards the restricted OS thread instead of returning it to `transportd`'s thread pool.
- Ruleset grants RW to `cwd`, `session_dir`, `/tmp`, and `/dev/null`; RO strictly to the tunnel's single `token_file`; RO+Exec to the runner executable; and RO to distro system paths (`/usr`, `/lib`, `/lib64`, `/bin`, `/sbin`, `/etc`, `/dev/urandom`). `/proc/self` is **never** pre-opened in the parent so restricted runners cannot read `transportd`'s `/proc/<pid>/cmdline`.
- **Deployment requirement**: because Landlock grants RW access to `/tmp`, production deployments **must** keep `--runtime-dir` (e.g. `/run/voltagent-transportd`) and `--oar-sessions-root` (e.g. `/var/lib/voltagent/harness-sessions`) **outside `/tmp`** (and `--oar-sessions-root` strictly outside `$HOME`) so cross-thread token and session isolation holds.
- **Safe container degradation**: if the kernel lacks Landlock (`ENOSYS`/`EOPNOTSUPP`) or a container seccomp policy blocks `PR_SET_NO_NEW_PRIVS` / `landlock_restrict_self` (`EPERM`/`EOPNOTSUPP`/`ENOSYS`), `transportd` still spawns the runner cleanly and reports `landlock.applied = false` with the exact errno reason.
