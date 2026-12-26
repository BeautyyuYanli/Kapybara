# Production Docker Compose Deployment (`deploy/`)

Production-grade, non-root, multi-container Docker Compose deployment for the split **Kapy + Kaly v3** stack.

## Architecture Overview

`compose.yaml` deploys **6 core long-running services** plus **2 one-shot schema migration jobs** (zero `KALY_MODE=all`, zero Vite dev server, zero `--reload`, zero cross-DB access, zero Redis RPC, zero published host ports on backend/data services):

| Service | Image / Build | Role | Networks | Published Ports |
| --- | --- | --- | --- | --- |
| `postgres` | `postgres:17-alpine` | Shared PostgreSQL 17 instance hosting two strictly isolated logical DBs (`kaly` and `kapy`, dedicated non-superuser roles, `PUBLIC` connect revoked) | `kaly-data`, `kapy-data` | none |
| `kaly-redis` | `redis:7-alpine` | Durable AOF Redis (`noeviction`) used strictly for lightweight wake nudges & SSE fan-out | `kaly-data` | none |
| `kaly-migrate` | `kaly-server.Dockerfile` | One-shot Alembic migration (`upgrade head` on `kaly` DB) | `kaly-data` | none |
| `kapy-migrate` | `kapy-backend.Dockerfile` | One-shot Alembic migration (`upgrade head` on `kapy` DB) | `kapy-data` | none |
| `kaly-gateway` | `kaly-server.Dockerfile` | Stateless Kaly API v3 + SSE (`GET /v3/threads/{id}/stream`) + direct Tier-1 OpenSOL Machine Ops (`KALY_MODE=gateway`, zero Redis RPC) | `kaly-data`, `app-edge`, `machine-egress` | none |
| `kaly-worker` | `kaly-server.Dockerfile` | Portless background Worker (`KALY_MODE=worker`, zero inbound ports); runs `pydantic-ai` loop, `OutboundCallbackWorker`, OpenSOL runtime, and Leader Maintenance; integrates with Kapy via built-in `KALY_ADMISSION_URL` & `KALY_CALLBACK_URL` | `kaly-data`, `kapy-internal`, `machine-egress` | none |
| `kapy-backend` | `kapy-backend.Dockerfile` | Isolated Kapy host FastAPI backend owning Rooms, Members, Messages, Providers, Machine Profiles, Agents & SSE fan-out | `kapy-data`, `app-edge`, `kapy-internal`, `frontend-edge` | none |
| `kapy-frontend` | `kapy-frontend.Dockerfile` | Unprivileged Nginx serving built Vue 3 SPA + `/api/*` & unbuffered SSE reverse proxy | `frontend-edge`, `public-edge` | `${KAPY_HTTP_BIND:-127.0.0.1}:${KAPY_HTTP_PORT:-8088}:8080` |

### Network Segmentation

- `kaly-data` (`internal: true`): `postgres`, `kaly-redis`, `kaly-migrate`, `kaly-gateway`, `kaly-worker`.
- `kapy-data` (`internal: true`): `postgres`, `kapy-migrate`, `kapy-backend`.
- `app-edge` (`internal: true`): `kapy-backend` -> `kaly-gateway` (`/v3/*` HTTP + SSE).
- `kapy-internal` (`internal: true`): `kaly-worker` -> `kapy-backend` (`/internal/kaly/wake-admission` & `/internal/kaly/callbacks`).
- `frontend-edge` (`internal: true`): `kapy-frontend` -> `kapy-backend`.
- `machine-egress` (`bridge`): outbound LLM provider and Tier-1 OpenSOL cloud sandbox access from `kaly-gateway` and `kaly-worker`.
- `public-edge` (`bridge`): host port binding on `kapy-frontend` only.

### Persistent Named Volumes

- `pg_data` -> `postgres:/var/lib/postgresql/data` (contains isolated `kaly` & `kapy` logical databases)
- `kaly_redis_data` -> `kaly-redis:/data`
- `kaly_artifacts_data` -> shared between `kaly-gateway` and `kaly-worker` at `/var/lib/kaly/artifacts`
- `kaly_machines_data` -> shared between `kaly-gateway` and `kaly-worker` at `/var/lib/kaly/machines`

### Direct Tier-1 OpenSOL Machines (Zero Redis RPC)

- Both `kaly-gateway` and `kaly-worker` run non-root (`UID 10001`), share `/var/lib/kaly/machines` and `/var/lib/kaly/artifacts`, and optionally access the host Docker socket (`${DOCKER_SOCK:-/var/run/docker.sock}`) via supplementary group `group_add: ["${DOCKER_GID:-0}"]`.
- `kaly-gateway` executes synchronous Direct Machine APIs (`/v3/machines/*`) directly against OpenSOL backends without routing payloads through Redis.
- `kapy-backend`, `kapy-frontend`, migration jobs, and data services have zero Docker socket access and zero `opensol` or `kaly` packages installed.

## Bootstrapping Secrets

All required secrets fail closed in `compose.yaml` if unset or empty (including when copying `.env.example` without populating values):

```bash
# Generates a mode 0600 .env with 256-bit random secrets (idempotent; won't overwrite existing .env)
./deploy/scripts/init-env.sh

# Alternative for initial .env creation: also generate a random KAPY_WEB_TOKEN for browser Bearer auth
./deploy/scripts/init-env.sh --with-web-token

# Verify compose configuration resolves cleanly
docker compose config -q
```

> **Warning**: Never run `./deploy/scripts/init-env.sh --force` against an initialized stack with existing PostgreSQL volumes (`pg_data`) or encrypted (`enc:v1:`) provider API keys. Regenerating DB passwords breaks Postgres authentication, and regenerating `KAPY_SECRET_ENCRYPTION_KEY` renders stored provider keys unreadable.

Never commit `.env` to version control.

## Startup & Shutdown

```bash
# Build all multi-stage production images and start the stack
docker compose up -d --build

# Check service status (6 running healthy, 2 migration jobs exited 0)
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

```bash
# Confirm fail-closed secret enforcement against .env.example (must exit non-zero)
docker compose --env-file .env.example config

# Confirm kaly-worker runs non-root and imports real opensol + built-in standalone adapter
docker compose exec kaly-worker id -u
docker compose exec kaly-worker python -c \
  "import opensol, kaly; from kaly.spi.loader import load_integration; print(load_integration('standalone').name)"

# Confirm kapy-backend has zero Kaly or OpenSOL packages installed
docker compose exec kapy-backend python -c \
  "import importlib.util; assert all(importlib.util.find_spec(m) is None for m in ('kaly', 'opensol')); print('isolated')"
```

## Automated Live E2E Verification

Run the self-contained end-to-end verification suite against a live running stack:

```bash
./deploy/scripts/init-env.sh
COMPOSE_PROJECT_NAME=kapy-verify KAPY_HTTP_PORT=18088 docker compose up -d --build
uv run deploy/scripts/e2e_compose_verify.py --project kapy-verify --port 18088

# Tear down the temporary verification stack
COMPOSE_PROJECT_NAME=kapy-verify docker compose down -v
```

If `KAPY_WEB_TOKEN` is enabled in `.env`, pass `--web-token "$KAPY_WEB_TOKEN"` (or export `KAPY_WEB_TOKEN`).
