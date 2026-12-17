# `packages/kaly-machine` — Kaly Machine-Side Runtime Library (Go)

Pure **Go 1.25+ library** implementing the in-guest Agent runtime surface inside a `Machine` (see [design/kaly/06-transport-mcp-and-oar.md](../../design/kaly/06-transport-mcp-and-oar.md) and [design/kaly/07-machine-opensol-and-transport.md](../../design/kaly/07-machine-opensol-and-transport.md)).

This module deliberately ships **no standalone binary** and **no `internal/` packages**. Host products (such as Kapy in [`apps/kapy/daemon`](../../apps/kapy/daemon/README.md)) import `packages/kaly-machine` and package their own static executable (e.g. `kapy daemon`) so that final Machine containers run the host's executable rather than a separate `kaly` binary.

## Exported Packages

- **`machine`** (root package): `Config`, `ParseOptions`, `ParseConfig`, `ControlHandlerOptions`, `Daemon`, `NewDaemon`, `Run`, `BuildControlHandler`, `RequireBearerAuth` — embeds CLI/env flag parsing with host-customizable `ProgramName`/`AppName`/`EnvPrefixes`/`ExtraCapabilities`/`ExtraControlRoutes`, Bearer-authenticated Forward Control Plane wiring (`GET /v1/capabilities`, `GET /v1/state`, `POST /v1/reset-ephemeral`), pluggable optional `files` and `oar` modules, and ordered graceful shutdown.
- **`tunnel`**: `/v1/tunnels` CRUD, 128-bit hex `tunnel_id` + 256-bit CSPRNG `tunnel_token` (indexed only by SHA-256 `byTokenHash`, written atomically `0600` to disk), `ActiveCount()`, `Reset()` (ephemeral fork reset without closing listeners), Reverse-H2-over-WS (`h2c` over `websocket.NetConn`), keepalive pings (`20s`/`10s`), `30s` reconnect grace with generation fencing (`gen++`), `5s` pending wait (`503`), and single-attempt zero-retry dispatch (`502`).
- **`proxy`**: Dual Loopback TCP (`127.0.0.1:<port>`) + optional `0600` Unix Domain Socket reverse proxy with fail-closed SHA-256 token auth, unconditional credential/forwarding/hop-by-hop header stripping, and unbuffered streaming (`FlushInterval = -1`, `DisableCompression = true`, `WriteTimeout = 0`, `IdleTimeout = 0`).
- **`files`** *(optional pluggable module)*: Interactive workspace browsing (`list`), bounded `offset`/`limit` preview, and streaming `/v1/files/*` endpoints strictly bounded to `--files-root` via Go 1.25 `os.Root`, with `rw | ro` enforcement.
- **`oar`** *(optional pluggable module)*: Machine-local OAR runner launch/control isolated to `<oar_sessions_root>/<thread_id>` strictly outside `$HOME`, independent Unix process groups (`Setpgid` + idempotent `SIGTERM -> SIGKILL`), minimal stripped child environments driven purely by `ForbiddenEnvVars`, `ActiveCount()`, `Reset(purgeSessionDirs)`, and NDJSON stdin/stdout + bounded SSE event streaming.
- **`httpx`**: Shared JSON response/error envelope helpers, CSPRNG hex generation, and idempotent `OnceCloseListener`.

**Explicit exclusions**: zero `/v1/exec`, zero `/v1/processes/*`, zero `/v1/jobs/*` endpoints, zero `tmux` integration, zero SQLite job ledgers, zero OS-level sandbox wrappers (such as Linux Landlock), zero vendor-specific business routes, and zero unauthenticated fallback paths on either listener (only `GET /healthz` on the control listener is unauthenticated).

## Verification (Go 1.25+)

```sh
cd packages/kaly-machine
go vet ./...
go test -race -count=1 ./...
```
