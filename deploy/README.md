# Production Docker Compose Deployment (`deploy/`)

Production-grade, non-root, multi-container Docker Compose deployment for the split **Kapy + Kaly v3** stack.

## Architecture Overview

`compose.yaml` deploys 9 strictly isolated services (zero `KALY_MODE=all`, zero Vite dev server, zero `--reload`, zero shared databases, and zero published host ports on backend/data services):

| Service | Image / Build | Role | Networks | Published Ports |
| --- | --- | --- | --- | --- |
| `kaly-postgres` | `postgres:17-alpine` | Dedicated Kaly PostgreSQL database | `kaly-data` | none |
| `kaly-redis` | `redis:7-alpine` | Durable AOF Redis (`noeviction`) for streams, wake nudges & Machine RPC | `kaly-data` | none |
| `kapy-postgres` | `postgres:17-alpine` | Dedicated Kapy control-plane PostgreSQL database | `kapy-data` | none |
| `kaly-migrate` | `kaly-server.Dockerfile` | One-shot Alembic migration (`upgrade head`) | `kaly-data` | none |
| `kapy-migrate` | `kapy-backend.Dockerfile` | One-shot Alembic migration (`upgrade head`) | `kapy-data` | none |
| `kaly-gateway` | `kaly-server.Dockerfile` | Stateless Kaly API v3 + `WS /v3/stream` (`KALY_MODE=gateway`) | `kaly-data`, `app-edge` | none |
| `kaly-worker` | `kaly-server.Dockerfile` | Portless background Worker (`KALY_MODE=worker`, zero inbound ports; mounts host Docker socket for managed `docker` machines) | `kaly-data`, `kapy-internal`, `worker-egress`, `managed-machines` | none |
| `kapy-backend` | `kapy-backend.Dockerfile` | Isolated Kapy FastAPI backend (multi-worker Uvicorn) | `kapy-data`, `app-edge`, `kapy-internal`, `frontend-edge` | none |
| `kapy-frontend` | `kapy-frontend.Dockerfile` | Unprivileged Nginx serving built Vue 3 SPA + `/api/*` & `WS /api/stream` proxy | `frontend-edge`, `public-edge` | `${KAPY_HTTP_BIND:-127.0.0.1}:${KAPY_HTTP_PORT:-8088}:8080` |

### Network Segmentation

- `kaly-data` (`internal: true`): Kaly PostgreSQL, Redis, migrate, gateway, worker.
- `kapy-data` (`internal: true`): Kapy PostgreSQL, migrate, backend.
- `app-edge` (`internal: true`): `kapy-backend` -> `kaly-gateway`.
- `kapy-internal` (`internal: true`): `kaly-worker` -> `kapy-backend` (`/internal/kaly/*`).
- `frontend-edge` (`internal: true`): `kapy-frontend` -> `kapy-backend`.
- `worker-egress` (`bridge`): outbound provider/sandbox access from `kaly-worker`.
- `managed-machines` (`bridge`): dedicated sandbox bridge shared between `kaly-worker` and sibling managed Docker machines (set `host_config.NetworkMode` to `<compose-project>_managed-machines` when dialing `kapy daemon` over `opensol_expose` without publishing host ports).
- `public-edge` (`bridge`): host port binding on `kapy-frontend` only.

### Persistent Named Volumes

- `kaly_pg_data` -> `kaly-postgres:/var/lib/postgresql/data`
- `kaly_redis_data` -> `kaly-redis:/data`
- `kapy_pg_data` -> `kapy-postgres:/var/lib/postgresql/data`
- `kaly_artifacts_data` -> shared between `kaly-gateway` and `kaly-worker` at `/var/lib/kaly/artifacts`
- `kaly_worker_machines_data` -> `kaly-worker:/var/lib/kaly/machines`
- `kaly_worker_oar_data` -> `kaly-worker:/var/lib/kaly/harness-sessions`

### Managed Docker Machines (Host Docker Socket)

- `kaly-worker` is the **only** service that mounts `${DOCKER_SOCK:-/var/run/docker.sock}:/var/run/docker.sock`; `kaly-gateway`, `kapy-backend`, `kapy-frontend`, migration jobs, and databases have zero Docker socket access.
- `kaly-worker` remains strictly non-root (`UID 10001`) and receives supplementary group access via `group_add: ["${DOCKER_GID:-0}"]`. `./deploy/scripts/init-env.sh` automatically detects `DOCKER_GID` from the host socket (`stat -c '%g' /var/run/docker.sock`). If updating an existing `.env`, add `DOCKER_SOCK=/var/run/docker.sock` and `DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)`.
- Pure Layer-1/2 OpenSOL `docker` managed machines (`daemon_dial.mode="none"`) operate directly over `/var/run/docker.sock` with zero extra network configuration. For Tier-2 `kapy daemon` containers (`kapy-machine:local` with `daemon_dial.mode="opensol_expose"`), set `default_sandbox_spec.host_config.NetworkMode` to `<compose-project>_managed-machines` so `kaly-worker` reaches the sibling container's port `8780` over the dedicated `managed-machines` bridge without publishing host ports or exposing internal databases/control-plane networks.

## Bootstrapping Secrets

All 6 required secrets fail closed in `compose.yaml` if unset or empty (including when copying `.env.example` without populating values):

```bash
# Generates a mode 0600 .env with 256-bit random secrets (idempotent; won't overwrite existing .env)
./deploy/scripts/init-env.sh

# Alternative for initial .env creation: also generate a random KAPY_WEB_TOKEN for browser Bearer/WS auth
# (on an existing stack, edit KAPY_WEB_TOKEN directly in .env instead of running --force)
./deploy/scripts/init-env.sh --with-web-token

# Verify compose configuration resolves cleanly
docker compose config -q
```

> **Warning**: Never run `./deploy/scripts/init-env.sh --force` against an initialized stack with existing PostgreSQL volumes (`kaly_pg_data`, `kapy_pg_data`) or encrypted (`enc:v1:`) provider API keys. Regenerating PostgreSQL passwords will lock services out of already-initialized databases, and regenerating `KAPY_SECRET_ENCRYPTION_KEY` will make existing encrypted provider API keys undecryptable.

Never commit `.env` to version control.

## Startup & Shutdown

```bash
# Build all multi-stage production images and start the stack
docker compose up -d --build

# Check service status (7 running healthy, 2 migration jobs exited 0)
docker compose ps -a

# Verify readiness through Nginx
curl -fsS "http://127.0.0.1:${KAPY_HTTP_PORT:-8088}/api/healthz"
curl -fsS "http://127.0.0.1:${KAPY_HTTP_PORT:-8088}/api/readyz?check_kaly=true"

# Stop gracefully (preserving persistent volumes)
docker compose down

# Stop and wipe all persistent volumes
docker compose down -v
```

## Image & Isolation Verification

Verify non-root execution, real Rust `opensol` + Go `kapy` binary (packaged from `apps/kapy/daemon` + `packages/kaly-machine`, with no Kaly-branded Machine daemon binary), zero-port Worker, and strict `kapy-backend` isolation:

```bash
# Confirm fail-closed secret enforcement against .env.example (must exit non-zero)
docker compose --env-file .env.example config

# Confirm kaly-worker runs non-root, imports real opensol + kapy SPI, and ships `kapy`
docker compose exec kaly-worker id -u
docker compose exec kaly-worker python -c \
  "import opensol, kaly, kapy_integration; from kaly.spi.loader import load_integration; print(load_integration('kapy').name)"
docker compose exec kaly-worker kapy --help
docker compose exec kaly-worker kapy daemon --help

# Build the standalone Kapy Machine sandbox image (runs `kapy daemon` inside containers)
docker build -f deploy/docker/kapy-machine.Dockerfile -t kapy-machine:local .
docker run --rm kapy-machine:local --help

# Confirm kapy-backend has zero Kaly or kapy_integration packages installed
docker compose exec kapy-backend python -c "import importlib.util; assert importlib.util.find_spec('kaly') is None and importlib.util.find_spec('kapy_integration') is None; print('isolated')"
```

## Automated Live E2E Verification

Run the self-contained end-to-end verification suite against a live running stack:

```bash
# Example using an isolated Compose project name and port
./deploy/scripts/init-env.sh
COMPOSE_PROJECT_NAME=kapy-verify KAPY_HTTP_PORT=18088 docker compose up -d --build
uv run deploy/scripts/e2e_compose_verify.py --project kapy-verify --port 18088

# Tear down the temporary verification stack
COMPOSE_PROJECT_NAME=kapy-verify docker compose down -v
```

If `KAPY_WEB_TOKEN` is enabled in `.env`, pass `--web-token "$KAPY_WEB_TOKEN"` (or export `KAPY_WEB_TOKEN`).
