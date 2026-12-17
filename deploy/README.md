# Production Docker Compose Deployment (`deploy/`)

Production-grade, non-root, multi-container Docker Compose deployment for the split **Kapy + VoltAgent v3** stack.

## Architecture Overview

`compose.yaml` deploys 9 strictly isolated services (zero `VOLTAGENT_MODE=all`, zero Vite dev server, zero `--reload`, zero shared databases, and zero published host ports on backend/data services):

| Service | Image / Build | Role | Networks | Published Ports |
| --- | --- | --- | --- | --- |
| `voltagent-postgres` | `postgres:17-alpine` | Dedicated VoltAgent PostgreSQL database | `voltagent-data` | none |
| `voltagent-redis` | `redis:7-alpine` | Durable AOF Redis (`noeviction`) for streams, wake nudges & Machine RPC | `voltagent-data` | none |
| `kapy-postgres` | `postgres:17-alpine` | Dedicated Kapy control-plane PostgreSQL database | `kapy-data` | none |
| `voltagent-migrate` | `voltagent-server.Dockerfile` | One-shot Alembic migration (`upgrade head`) | `voltagent-data` | none |
| `kapy-migrate` | `kapy-backend.Dockerfile` | One-shot Alembic migration (`upgrade head`) | `kapy-data` | none |
| `voltagent-gateway` | `voltagent-server.Dockerfile` | Stateless VoltAgent API v3 + `WS /v3/stream` (`VOLTAGENT_MODE=gateway`) | `voltagent-data`, `app-edge` | none |
| `voltagent-worker` | `voltagent-server.Dockerfile` | Portless background Worker (`VOLTAGENT_MODE=worker`, zero inbound ports) | `voltagent-data`, `kapy-internal`, `worker-egress` | none |
| `kapy-backend` | `kapy-backend.Dockerfile` | Isolated Kapy FastAPI backend (multi-worker Uvicorn) | `kapy-data`, `app-edge`, `kapy-internal`, `frontend-edge` | none |
| `kapy-frontend` | `kapy-frontend.Dockerfile` | Unprivileged Nginx serving built Vue 3 SPA + `/api/*` & `WS /api/stream` proxy | `frontend-edge`, `public-edge` | `${KAPY_HTTP_BIND:-127.0.0.1}:${KAPY_HTTP_PORT:-8088}:8080` |

### Network Segmentation

- `voltagent-data` (`internal: true`): VoltAgent PostgreSQL, Redis, migrate, gateway, worker.
- `kapy-data` (`internal: true`): Kapy PostgreSQL, migrate, backend.
- `app-edge` (`internal: true`): `kapy-backend` -> `voltagent-gateway`.
- `kapy-internal` (`internal: true`): `voltagent-worker` -> `kapy-backend` (`/internal/voltagent/*`).
- `frontend-edge` (`internal: true`): `kapy-frontend` -> `kapy-backend`.
- `worker-egress` (`bridge`): outbound provider/sandbox access from `voltagent-worker`.
- `public-edge` (`bridge`): host port binding on `kapy-frontend` only.

### Persistent Named Volumes

- `voltagent_pg_data` -> `voltagent-postgres:/var/lib/postgresql/data`
- `voltagent_redis_data` -> `voltagent-redis:/data`
- `kapy_pg_data` -> `kapy-postgres:/var/lib/postgresql/data`
- `voltagent_artifacts_data` -> shared between `voltagent-gateway` and `voltagent-worker` at `/var/lib/voltagent/artifacts`
- `voltagent_worker_machines_data` -> `voltagent-worker:/var/lib/voltagent/machines`
- `voltagent_worker_oar_data` -> `voltagent-worker:/var/lib/voltagent/harness-sessions`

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

> **Warning**: Never run `./deploy/scripts/init-env.sh --force` against an initialized stack with existing PostgreSQL volumes (`voltagent_pg_data`, `kapy_pg_data`) or encrypted (`enc:v1:`) provider API keys. Regenerating PostgreSQL passwords will lock services out of already-initialized databases, and regenerating `KAPY_SECRET_ENCRYPTION_KEY` will make existing encrypted provider API keys undecryptable.

Never commit `.env` to version control.

## Startup & Shutdown

```bash
# Build all multi-stage production images and start the stack
docker compose up -d --build

# Check service status (7 running healthy, 2 migration jobs exited 0)
docker compose ps -a

# Verify readiness through Nginx
curl -fsS "http://127.0.0.1:${KAPY_HTTP_PORT:-8088}/api/healthz"
curl -fsS "http://127.0.0.1:${KAPY_HTTP_PORT:-8088}/api/readyz?check_voltagent=true"

# Stop gracefully (preserving persistent volumes)
docker compose down

# Stop and wipe all persistent volumes
docker compose down -v
```

## Image & Isolation Verification

Verify non-root execution, real Rust `opensol` + Go `kapy` binary (packaged from `apps/kapy/daemon` + `packages/voltagent-machine`, with no VoltAgent-branded Machine daemon binary), zero-port Worker, and strict `kapy-backend` isolation:

```bash
# Confirm fail-closed secret enforcement against .env.example (must exit non-zero)
docker compose --env-file .env.example config

# Confirm voltagent-worker runs non-root, imports real opensol + kapy SPI, and ships `kapy`
docker compose exec voltagent-worker id -u
docker compose exec voltagent-worker python -c \
  "import opensol, voltagent, kapy_integration; from voltagent.spi.loader import load_integration; print(load_integration('kapy').name)"
docker compose exec voltagent-worker kapy --help
docker compose exec voltagent-worker kapy daemon --help

# Build the standalone Kapy Machine sandbox image (runs `kapy daemon` inside containers)
docker build -f deploy/docker/kapy-machine.Dockerfile -t kapy-machine:local .
docker run --rm kapy-machine:local --help

# Confirm kapy-backend has zero VoltAgent or kapy_integration packages installed
docker compose exec kapy-backend python -c "import importlib.util; assert importlib.util.find_spec('voltagent') is None and importlib.util.find_spec('kapy_integration') is None; print('isolated')"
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
