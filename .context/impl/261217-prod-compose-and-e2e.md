# Production Docker Compose Deployment & Live E2E Verification (`prod-compose-and-e2e`)

## 1. Interfaces & Contracts

### 1.1 Public HTTP / WebSocket Edge (`kapy-frontend` / Nginx)
- Single host-published entrypoint: `${KAPY_HTTP_BIND:-127.0.0.1}:${KAPY_HTTP_PORT:-8088}` -> unprivileged Nginx container port `8080`.
- Reverse proxy & SPA routes (`deploy/nginx/default.conf`):
  - `GET /nginx-health` -> `200 text/plain ("ok\n")` (unauthenticated edge liveness).
  - `GET /api/healthz` -> proxied to `http://kapy-backend:8001/healthz`.
  - `GET /api/readyz` -> proxied to `http://kapy-backend:8001/readyz` (preserving query parameters such as `?check_kaly=true`).
  - `WS /api/stream` -> dedicated unbuffered WebSocket upgrade proxy to `http://kapy-backend:8001` (`proxy_http_version 1.1`, `3600s` read/send timeouts).
  - `/api/*` -> unbuffered HTTP proxy to `http://kapy-backend:8001` (`client_max_body_size 100m`, `300s` read/send timeouts, forwarding `Host`, `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`).
  - `/assets/*` -> single `Cache-Control: public, max-age=31536000, immutable` header.
  - `/index.html` and Vue Router history-mode fallback (`try_files $uri $uri/ /index.html`) -> `Cache-Control: no-cache`.
  - Baseline security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, `server_tokens off`) applied uniformly across all locations.

### 1.2 Environment & Fail-Closed Secret Contract
- `compose.yaml` enforces fail-closed interpolation (`${VAR:?Run ./deploy/scripts/init-env.sh first}`) for six required secrets: `KALY_POSTGRES_PASSWORD`, `KAPY_POSTGRES_PASSWORD`, `KALY_API_TOKEN`, `KAPY_INTERNAL_TOKEN`, `KAPY_SECRET_ENCRYPTION_KEY`, and `KAPY_INTEGRATION_ARTIFACT_SIGNING_SECRET`.
- `.env.example` documents all variables and intentionally leaves the six required secrets blank so direct template copies remain fail-closed.
- `deploy/scripts/init-env.sh` atomically creates a `0600` `.env` file (`--with-web-token` optional for initial creation; idempotent by default; `--force` documented as destructive to existing initialized PostgreSQL volumes and `enc:v1:` encrypted provider API keys).

### 1.3 Cross-Service SPI Integration Contracts (`kapy_integration` / `kaly-server`)
- `KapyAdmissionProvider.admit()` (`packages/kapy_integration/src/kapy_integration/admission.py`) normalizes Kapy's wire `runtime_config` at the SPI boundary: non-blank string `provider.kind` populates missing/blank `provider.type`, and non-blank string `harness` populates missing/blank `harness_type`, preserving original keys, explicit overrides, and `config_hash` verbatim without mutating caller inputs.
- `KapyArtifactStore.local_fs_store` (`packages/kapy_integration/src/kapy_integration/artifact_store.py`) exposes a read-only `LocalFsArtifactStore | None` property (returning the underlying local store under `local_fs` and `None` under `s3`).
- `apps/kaly/server/src/kaly/app.py` unwraps `local_fs_store` once during `create_worker_runtime()` and `create_app()` assembly so Gateway artifact blob routes (`/v3/artifacts/blob/{token}`), Worker `MachineRpcWorker`, `PortableSnapshotBackend`, `KalyRuntimeToolExecutor`, and `OarTurnDriver` use direct local-FS operations when configured, while keeping `_RuntimeInfra.integration.artifact_store` and `app.state.integration` bound to the original `KapyArtifactStore` for shutdown cleanup.

## 2. Deployment Topology, Storage & Network Isolation

### 2.1 9-Service Split Architecture (`compose.yaml`)
- **Data stores (zero host ports)**: `kaly-postgres` (`postgres:17-alpine`), `kaly-redis` (`redis:7-alpine`, `--appendonly yes --maxmemory-policy noeviction`), `kapy-postgres` (`postgres:17-alpine`).
- **One-shot migrations (`restart: "no"`)**: `kaly-migrate` (`alembic -c /app/apps/kaly/server/alembic.ini upgrade head`), `kapy-migrate` (`alembic -c /app/apps/kapy/backend/alembic.ini upgrade head`).
- **Stateless API gateway (zero host ports)**: `kaly-gateway` (`KALY_MODE=gateway`, `KALY_INTEGRATION=kapy`, production `uvicorn kaly.app:create_app --factory`, ready probe `GET /readyz`).
- **Portless execution worker (zero `ports`, zero `expose`, zero container `LISTEN` sockets)**: `kaly-worker` (`KALY_MODE=worker`, `KALY_INTEGRATION=kapy`, portless healthcheck verifying `/var/run/kaly/worker-healthy` `mtime <= 30s`).
- **Isolated Kapy backend (zero host ports)**: `kapy-backend` (production `uvicorn kapy.app:create_app --factory` with `WEB_CONCURRENCY`, ready probe `GET /readyz?check_kaly=true`, built without `kaly` or `kapy_integration` packages).
- **Hardened static SPA + reverse proxy**: `kapy-frontend` (`nginxinc/nginx-unprivileged:1.27-alpine`, serving compiled Vue 3 `dist/`).

### 2.2 Segmented Networks & Named Volumes
- **7 Networks**: 5 internal-only networks (`kaly-data`, `kapy-data`, `app-edge`, `kapy-internal`, `frontend-edge`) plus `worker-egress` (outbound LLM/provider traffic for `kaly-worker`) and `public-edge` (host port publishing for `kapy-frontend` only).
- **6 Named Volumes**: `kaly_pg_data`, `kaly_redis_data`, `kapy_pg_data`, `kaly_artifacts_data` (shared across `kaly-gateway` and `kaly-worker` at `/var/lib/kaly/artifacts`), `kaly_worker_machines_data` (`/var/lib/kaly/machines`), and `kaly_worker_oar_data` (`/var/lib/kaly/harness-sessions`).

### 2.3 Container Packaging & Runtime Invariants
- `kaly-server.Dockerfile`: 4-stage build (`golang:1.25-alpine` static `CGO_ENABLED=0` `/usr/local/bin/kaly-transportd` + `rust:1-slim-trixie` `maturin` `opensol` `abi3-py312` wheel + `python:3.12-slim-trixie` `/opt/venv` -> non-root UID `10001` runtime). Omits `EXPOSE` so `kaly-worker` carries zero `ExposedPorts`; keeps `/var/lib/kaly/*` and `/var/run/kaly` outside `$HOME=/home/kaly` and `/tmp` for Go `kaly-transportd` and Landlock invariants.
- `kapy-backend.Dockerfile`: 2-stage build copying strictly `apps/kapy/backend`, running as non-root UID `10002`.
- `kapy-frontend.Dockerfile`: 2-stage build (`node:22-alpine` -> `nginxinc/nginx-unprivileged:1.27-alpine`, UID `101`).

## 3. Lifecycles & Live Verification

- Startup ordering gates application services behind healthy data stores and `service_completed_successfully` migrations; `kapy-backend` gates on `kaly-gateway: service_healthy`; `kaly-worker` gates on `kapy-backend: service_healthy`; `kapy-frontend` gates on `kapy-backend: service_healthy`.
- Graceful shutdown windows: `kaly-gateway` (`stop_grace_period: 30s`, Uvicorn `--timeout-graceful-shutdown 25`), `kaly-worker` (`stop_grace_period: 45s`, `KALY_WORKER_DRAIN_GRACE_SECONDS=35`), `kapy-backend` (`stop_grace_period: 25s`, Uvicorn `--timeout-graceful-shutdown 20`).
- `deploy/scripts/e2e_compose_verify.py` validates live production stacks end-to-end strictly through Nginx across 21 checks: container health/migrations, non-root UIDs and toolchain absence, port and package isolation, zero-port `kaly-worker` with `opensol` + `kapy_integration` + `kaly-transportd`, SPA root/nested fallback and security/caching headers, `/api/healthz` & `/api/readyz?check_kaly=true`, ephemeral authenticated mock OpenAI on `worker-egress` (cleaned up on exit), split-mode Machine RPC with live `kaly-transportd` process/UDS proof and cross-container gateway artifact blob fetch, live streaming agent turns with `thread_b` non-wake isolation and `after_seq` WS replay, scoped FTS search, credits/auto-wake pause toggle, `PATCH /api/agents/{id}` `config_changed`, Stage 2 `retire` (`409 channel_retired` + Worker GC `retired -> destroyed` + `transportd` teardown), and Stage 3 `tombstones` (`artifacts_purged=True`, `410 tombstoned`, bookmark cleanup).
