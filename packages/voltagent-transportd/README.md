# `packages/voltagent-transportd` — VoltAgent Machine-Side Transport Library (Go)

Pure **Go 1.25+ library** implementing everything VoltAgent needs inside a `Machine` (see [design/voltagent/06-transport-mcp-and-oar.md](../../design/voltagent/06-transport-mcp-and-oar.md) and [design/voltagent/07-machine-opensol-and-transport.md](../../design/voltagent/07-machine-opensol-and-transport.md)).

This module deliberately ships **no standalone binary** and **no `internal/` packages**. Host products (such as Kapy in [`apps/kapy/daemon`](../../apps/kapy/daemon/README.md)) import `packages/voltagent-transportd` and package their own static executable (e.g. `kapy daemon`) so that final Machine containers run the host's executable rather than a separate `voltagent` binary.

## Exported Packages

- **`transportd`** (root package): `Config`, `ParseOptions`, `ParseConfig`, `Daemon`, `NewDaemon`, `Run`, `BuildControlHandler`, `RequireBearerAuth` — embeds CLI/env flag parsing with host-customizable `ProgramName`/`AppName`/`EnvPrefixes`/`ExtraControlRoutes`, Bearer-authenticated Forward Control Plane wiring, and ordered graceful shutdown.
- **`tunnel`**: `/v1/tunnels` CRUD, 128-bit hex `tunnel_id` + 256-bit CSPRNG `tunnel_token` (indexed only by SHA-256 `byTokenHash`, written atomically `0600` to disk), Reverse-H2-over-WS (`h2c` over `websocket.NetConn`), keepalive pings (`20s`/`10s`), `30s` reconnect grace with generation fencing (`gen++`), `5s` pending wait (`503`), and single-attempt zero-retry dispatch (`502`).
- **`proxy`**: Dual Loopback TCP (`127.0.0.1:<port>`) + optional `0600` Unix Domain Socket reverse proxy with fail-closed SHA-256 token auth, unconditional credential/forwarding/hop-by-hop header stripping, and unbuffered streaming (`FlushInterval = -1`, `DisableCompression = true`, `WriteTimeout = 0`, `IdleTimeout = 0`).
- **`files`**: Streaming Direct Machine `/v1/files/*` endpoints strictly bounded to `--files-root` via Go 1.25 `os.Root` (`os.OpenRoot`, `os.Root.Rename`, `os.Root.MkdirAll`), with `rw | ro` enforcement.
- **`oar`**: Machine-local OAR runner launch/control isolated to `<oar_sessions_root>/<thread_id>` strictly outside `$HOME`, independent Unix process groups (`Setpgid` + idempotent `SIGTERM -> SIGKILL`), NDJSON stdin/stdout + bounded SSE event streaming, and per-spawn thread-locked Linux Landlock scoping.
- **`httpx`**: Shared JSON response/error envelope helpers, CSPRNG hex generation, and idempotent `OnceCloseListener`.

**Explicit exclusions**: zero `/v1/jobs/*` endpoints, zero `tmux` integration, zero SQLite job ledgers, zero vendor-specific business routes, and zero unauthenticated fallback paths on either listener (only `GET /healthz` on the control listener is unauthenticated).

## Verification (Go 1.25+)

```sh
cd packages/voltagent-transportd
go vet ./...
go test -race -count=1 ./...
```
