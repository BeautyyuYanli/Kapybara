# `apps/kapy/daemon` (`kapy` Machine Executable)

Kapy's Machine-side Go binary (`kapy`), packaged by importing the host-agnostic
VoltAgent Machine library [`packages/voltagent-transportd`](../../../packages/voltagent-transportd/README.md).

## Why This Separation Exists

VoltAgent exposes its Machine-side capabilities (`tunnel`, `proxy`, `files`,
`oar`, and the control-plane lifecycle `Daemon`/`Run`) strictly as a reusable Go
library in `packages/voltagent-transportd/`. Kapy compiles the actual binary
that ships inside Machine sandboxes and worker containers (`kapy`), keeping
container entrypoints, defaults, CLI subcommands, and branding under Kapy.

## Subcommands

- `kapy daemon [flags...]`: Starts the Kapy Machine transport daemon.
  - Accepts all flags from `packages/voltagent-transportd` (`--control-listen`,
    `--control-token`, `--proxy-listen`, `--proxy-uds`, `--runtime-dir`,
    `--files-root`, `--files-mode`, `--oar-sessions-root`, `--oar-runner-cmd`,
    `--oar-landlock`).
  - Environment variable fallback priority: `KAPY_DAEMON_*` first, then
    `VOLTAGENT_TRANSPORTD_*` (CLI flags always take precedence).
  - Kapy defaults:
    - `--runtime-dir=/run/kapy`
    - `--oar-sessions-root=/var/lib/kapy/harness-sessions`
    - `--files-root=/workspace`
  - Both `KAPY_DAEMON_CONTROL_TOKEN` and `VOLTAGENT_TRANSPORTD_CONTROL_TOKEN`
    are stripped and rejected from OAR child process environments.
- `kapy version`: Prints `kapy <version>`.
- `kapy help`: Prints top-level usage.

## Build & Test

```bash
cd apps/kapy/daemon
go vet ./...
go test -race -count=1 ./...
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o kapy ./cmd/kapy
```
