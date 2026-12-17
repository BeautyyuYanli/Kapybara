# `apps/kapy/daemon` (`kapy` Machine Executable)

Kapy's Machine-side Go binary (`kapy`), packaged by importing the host-agnostic
Kaly Machine library [`packages/kaly-machine`](../../../packages/kaly-machine/README.md).

## Why This Separation Exists

Kaly exposes its Machine-side capabilities (`tunnel`, `proxy`, optional `files`,
optional `oar`, and the control-plane lifecycle `Daemon`/`Run`) strictly as a
reusable Go library in `packages/kaly-machine/`. Kapy compiles the actual binary
that ships inside Machine sandboxes and worker containers (`kapy`), keeping
container entrypoints, defaults, CLI subcommands, and branding under Kapy.

## Subcommands

- `kapy daemon [flags...]`: Starts the Kapy Machine daemon.
  - Accepts all flags from `packages/kaly-machine` (`--control-listen`,
    `--control-token`, `--proxy-listen`, `--proxy-uds`, `--runtime-dir`,
    `--enable-files`, `--files-root`, `--files-mode`, `--enable-oar`,
    `--oar-sessions-root`, `--oar-runner-cmd`).
  - Environment variable fallback priority: `KAPY_DAEMON_*` first, then
    `KALY_MACHINE_*` (CLI flags always take precedence).
  - Kapy defaults:
    - `--runtime-dir=/run/kapy`
    - `--oar-sessions-root=/var/lib/kapy/harness-sessions`
    - `--files-root=/workspace`
  - Both `KAPY_DAEMON_CONTROL_TOKEN` and `KALY_MACHINE_CONTROL_TOKEN`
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
