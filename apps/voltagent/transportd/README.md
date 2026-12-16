# `apps/voltagent/transportd` — Machine-Side Reverse-H2 Transport Daemon (Go)

Independent **Go** static binary (`voltagent-transportd`) implementing the Machine-side daemon specified in [design/voltagent/06-transport-mcp-and-oar.md](../../../design/voltagent/06-transport-mcp-and-oar.md) and [design/voltagent/07-machine-opensol-and-transport.md](../../../design/voltagent/07-machine-opensol-and-transport.md):

- `cmd/voltagent-transportd/`: CLI entrypoint (`CGO_ENABLED=0` static build)
- `internal/tunnel/`: `/v1/tunnels` CRUD, 256-bit CSPRNG `tunnel_token` (SHA-256 `byTokenHash` + `0600` token file), Reverse-H2-over-WS client, 30s reconnect grace (`gen++`), fail-fast non-retry
- `internal/proxy/`: Dual Loopback TCP (`127.0.0.1:<port>`) + UDS (`proxy.sock`) unbuffered reverse proxy (`FlushInterval = -1`, `DisableCompression = true`, strict header stripping)
- `internal/files/`: Streaming Direct Machine `/v1/files/*` endpoints
- `internal/oar/`: Machine-local `voltagent-oar-runner` launch/control isolated to `/var/lib/voltagent/harness-sessions/<thread_id>`

Explicitly excludes daemon-side job-queue APIs (`/v1/jobs/*`), terminal multiplexers (`tmux`), SQLite job ledgers, and host-specific business routes.

```sh
cd apps/voltagent/transportd
go build ./cmd/voltagent-transportd
```
