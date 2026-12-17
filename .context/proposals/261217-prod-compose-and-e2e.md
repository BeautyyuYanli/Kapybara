# Production Docker Compose Deployment & Live E2E Verification (`prod-compose-and-e2e`)

## 1. Goal & Scope

Deliver a production-grade, non-root, multi-container Docker Compose deployment for the full Kapy + Kaly v3 stack, paired with an automated live end-to-end verification suite and targeted runtime integration fixes uncovered at the `kaly-server` / `kapy-integration` boundary.

### File Ownership

- Root configuration:
  - `compose.yaml`
  - `.env.example`
  - `.dockerignore`
- Deployment assets under `deploy/`:
  - `deploy/docker/kaly-server.Dockerfile`
  - `deploy/docker/kapy-backend.Dockerfile`
  - `deploy/docker/kapy-frontend.Dockerfile`
  - `deploy/nginx/default.conf`
  - `deploy/scripts/init-env.sh`
  - `deploy/scripts/e2e_compose_verify.py`
  - `deploy/README.md`
- Narrowly scoped runtime integration fixes (preserving all existing unit tests and isolation invariants):
  - `packages/kapy_integration/src/kapy_integration/admission.py` (normalize Kapy `provider.kind` -> `provider.type` and string `harness` -> `harness_type` at the SPI adapter boundary)
  - `packages/kapy_integration/src/kapy_integration/artifact_store.py` (expose read-only `local_fs_store -> LocalFsArtifactStore | None`) + `apps/kaly/server/src/kaly/app.py` (unwrap local-FS artifact store once at runtime assembly while keeping `_RuntimeInfra.integration.artifact_store` intact for lifecycle cleanup)
  - Corresponding regression tests under `apps/kaly/server/tests/` and `packages/kapy_integration/tests/`

`.env` and `uv.lock` are never committed.

---

## 2. Container Image Architecture (`deploy/docker/`)

All production images use multi-stage builds, omit dev dependencies and build toolchains (`go`, `cargo`, `rustc`, `gcc`, `node`, `npm`, `uv`) from runtime layers, and run as dedicated non-root users. All builds use the repository root `.` as context, pruned by a root `.dockerignore` (excluding `.git`, `.venv`, `node_modules`, `target`, `dist`, `.env`, `.env.*`, `*.sqlite3*`, caches, `.context`, and test artifacts while keeping `!.env.example` irrelevant to build).

### 2.1 `deploy/docker/kaly-server.Dockerfile`

Shared production image for `kaly-migrate`, `kaly-gateway`, and `kaly-worker`:

1. **Stage `transportd-builder` (`golang:1.25-alpine`)**:
   - Copies `apps/kaly/transportd/go.mod` and `go.sum`, downloads Go modules, copies `apps/kaly/transportd/`, and compiles a static zero-CGO binary:
     `CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/kaly-transportd ./cmd/kaly-transportd`.
2. **Stage `opensol-builder` (`rust:1-slim-trixie`, rust >= 1.89 for Rust 2024 edition)**:
   - Installs `python3`, `python3-venv`, `ca-certificates`, and `maturin>=1.10,<2` in an isolated build venv.
   - Copies `packages/opensol/` and builds the real Rust-backed `opensol` wheel (`pyo3` with `abi3-py312` feature, producing a `cp312-abi3` Linux wheel compatible with Python 3.12+ on Debian trixie glibc):
     `maturin build --release --locked --out /out/wheels --manifest-path packages/opensol/bindings/python/Cargo.toml`.
3. **Stage `python-builder` (`python:3.12-slim-trixie`)**:
   - Copies `uv` binary from `ghcr.io/astral-sh/uv:0.11` (used strictly inside this build stage).
   - Creates `/opt/venv` with Python 3.12.
   - Copies minimal package sources needed for Kaly + Kapy SPI (`apps/kaly/server`, `packages/kapy_integration`) and the compiled `/out/wheels/opensol-*.whl` from `opensol-builder`.
   - Installs `apps/kaly/server`, `packages/kapy_integration`, and `/out/wheels/opensol-*.whl` into `/opt/venv` with no dev dependencies and cleans caches. Does NOT copy or install `apps/kapy/backend`.
4. **Stage `runtime` (`python:3.12-slim-trixie`)**:
   - Matching Debian `trixie` base guarantees glibc compatibility with `opensol._native`.
   - Installs minimal runtime packages (`ca-certificates`) and creates non-root user/group `kaly` (`UID 10001`, `GID 10001`, `HOME=/home/kaly`).
   - Copies `/opt/venv` from `python-builder` and `/usr/local/bin/kaly-transportd` (`0755`) from `transportd-builder`.
   - Copies `apps/kaly/server/alembic.ini` and `apps/kaly/server/migrations/` to `/app/apps/kaly/server/`.
   - Creates and chowns `/var/lib/kaly/{artifacts,machines,harness-sessions}` and `/var/run/kaly` to `kaly:kaly` (`0750`). Keeping `HOME=/home/kaly` and runtime/session paths under `/var/lib/kaly` and `/var/run/kaly` satisfies Go `transportd`'s strict startup invariants (outside `$HOME` and outside `/tmp` for Landlock scoping).
   - Sets `PATH="/opt/venv/bin:$PATH"`, `PYTHONUNBUFFERED=1`, `PYTHONDONTWRITEBYTECODE=1`, `HOME=/home/kaly`.
   - Switches to `USER kaly`.
   - Default `CMD ["kaly-server"]`.

### 2.2 `deploy/docker/kapy-backend.Dockerfile`

Dedicated production image for `kapy-migrate` and `kapy-backend`, enforcing complete package isolation from Kaly:

1. **Stage `builder` (`python:3.12-slim-trixie`)**:
   - Copies `uv` from `ghcr.io/astral-sh/uv:0.11`, creates `/opt/venv`.
   - Copies ONLY `apps/kapy/backend/` — never copies `apps/kaly/` or `packages/kapy_integration/`.
   - Installs `apps/kapy/backend` (runtime dependencies only, zero dev dependencies) into `/opt/venv`.
2. **Stage `runtime` (`python:3.12-slim-trixie`)**:
   - Installs `ca-certificates`, creates non-root user/group `kapy` (`UID 10002`, `GID 10002`, `HOME=/home/kapy`).
   - Copies `/opt/venv` from `builder`, and copies `apps/kapy/backend/alembic.ini` and `apps/kapy/backend/migrations/` to `/app/apps/kapy/backend/`.
   - Sets `PATH="/opt/venv/bin:$PATH"`, `PYTHONUNBUFFERED=1`, `PYTHONDONTWRITEBYTECODE=1`.
   - Switches to `USER kapy`.
   - Default `CMD ["uvicorn", "kapy.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8001", "--proxy-headers", "--forwarded-allow-ips=*", "--timeout-graceful-shutdown", "20"]` (zero `--reload`; multi-worker concurrency configurable via `WEB_CONCURRENCY`, defaulting to `2` in `compose.yaml`).

### 2.3 `deploy/docker/kapy-frontend.Dockerfile`

1. **Stage `builder` (`node:22-alpine`)**:
   - Copies `apps/kapy/frontend/package.json` and `apps/kapy/frontend/package-lock.json`, runs `npm ci`.
   - Copies `apps/kapy/frontend/`, runs `npm run build` (runs `vue-tsc --noEmit && vite build`) producing `/build/dist`.
2. **Stage `runtime` (`nginxinc/nginx-unprivileged:1.27-alpine`)**:
   - Copies `deploy/nginx/default.conf` to `/etc/nginx/conf.d/default.conf`.
   - Copies `/build/dist` to `/usr/share/nginx/html`.
   - Runs as built-in unprivileged Nginx user on container port `8080`. No Vite dev server or Node runtime exists in the final image.

---

## 3. Production Nginx Reverse Proxy (`deploy/nginx/default.conf`)

- Top-level `map $http_upgrade $connection_upgrade { default upgrade; '' close; }`.
- `server` listens on `8080`, `server_tokens off`, `client_max_body_size 100m`.
- Gzip enabled (`gzip on; gzip_vary on; gzip_comp_level 5; gzip_min_length 1024;`) for HTML, CSS, JS, JSON, XML, SVG.
- Security headers applied consistently across server and every `location` that defines `add_header` (avoiding Nginx `add_header` inheritance drop):
  - `X-Content-Type-Options: nosniff`
  - `X-Frame-Options: DENY`
  - `Referrer-Policy: strict-origin-when-cross-origin`
- Route layout:
  - `location = /nginx-health`: returns `200 "ok\n"` (`access_log off`).
  - `location = /api/healthz`: proxies to `http://kapy-backend:8001/healthz` with `Host`, `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`.
  - `location = /api/readyz`: proxies to `http://kapy-backend:8001/readyz` (preserving query parameters such as `?check_kaly=true`).
  - `location = /api/stream`: dedicated WebSocket proxy to `http://kapy-backend:8001` (`proxy_http_version 1.1`, `Upgrade $http_upgrade`, `Connection $connection_upgrade`, `proxy_buffering off`, `proxy_read_timeout 3600s`, `proxy_send_timeout 3600s`, standard forwarding headers).
  - `location /api/`: reverse proxy to `http://kapy-backend:8001` (`proxy_http_version 1.1`, `proxy_buffering off`, `proxy_request_buffering off`, `proxy_read_timeout 300s`, `proxy_send_timeout 300s`, standard forwarding headers).
  - `location /assets/`: `expires 1y; add_header Cache-Control "public, max-age=31536000, immutable" always;` plus security headers.
  - `location = /index.html`: `add_header Cache-Control "no-cache" always;` plus security headers.
  - `location /`: `try_files $uri $uri/ /index.html;` (internally resolves SPA routes through `location = /index.html`).

---

## 4. Production Compose Topology, Networks, Volumes & Secrets

### 4.1 9-Service Split Topology (`compose.yaml`)

No `KALY_MODE=all`, no shared databases, and zero host ports published on any backend/data service.

| Service | Image / Build | Role & Command | Dependencies | Healthcheck | Networks | Host Ports |
| --- | --- | --- | --- | --- | --- | --- |
| `kaly-postgres` | `postgres:17-alpine` | Independent Kaly DB (`kaly`) | — | `pg_isready -U ${KALY_POSTGRES_USER:-kaly} -d ${KALY_POSTGRES_DB:-kaly}` | `kaly-data` | none |
| `kaly-redis` | `redis:7-alpine` | `--appendonly yes --maxmemory-policy noeviction` | — | `redis-cli ping` | `kaly-data` | none |
| `kapy-postgres` | `postgres:17-alpine` | Independent Kapy DB (`kapy`) | — | `pg_isready -U ${KAPY_POSTGRES_USER:-kapy} -d ${KAPY_POSTGRES_DB:-kapy}` | `kapy-data` | none |
| `kaly-migrate` | `kaly-server.Dockerfile` | `alembic -c /app/apps/kaly/server/alembic.ini upgrade head` (`restart: "no"`) | `kaly-postgres: service_healthy` | — (one-shot) | `kaly-data` | none |
| `kapy-migrate` | `kapy-backend.Dockerfile` | `alembic -c /app/apps/kapy/backend/alembic.ini upgrade head` (`restart: "no"`) | `kapy-postgres: service_healthy` | — (one-shot) | `kapy-data` | none |
| `kaly-gateway` | `kaly-server.Dockerfile` | `KALY_MODE=gateway`, `uvicorn kaly.app:create_app --factory --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 25` | `kaly-migrate: service_completed_successfully`, `kaly-redis: service_healthy` | Python stdlib `GET http://127.0.0.1:8000/readyz` | `kaly-data`, `app-edge` | none |
| `kaly-worker` | `kaly-server.Dockerfile` | `KALY_MODE=worker`, `kaly-server` (zero inbound TCP ports) | `kaly-migrate: service_completed_successfully`, `kaly-redis: service_healthy`, `kapy-backend: service_healthy` | Python stdlib check: `/var/run/kaly/worker-healthy` exists and `mtime <= 30s` | `kaly-data`, `kapy-internal`, `worker-egress` | none (`ports` and `expose` omitted) |
| `kapy-backend` | `kapy-backend.Dockerfile` | Production `uvicorn kapy.app:create_app --factory ... --port 8001` (`WEB_CONCURRENCY=${KAPY_WEB_CONCURRENCY:-2}`) | `kapy-migrate: service_completed_successfully`, `kaly-gateway: service_healthy` | Python stdlib `GET http://127.0.0.1:8001/readyz?check_kaly=true` | `kapy-data`, `app-edge`, `kapy-internal`, `frontend-edge` | none |
| `kapy-frontend` | `kapy-frontend.Dockerfile` | Hardened unprivileged Nginx on `:8080` | `kapy-backend: service_healthy` | `wget -qO- http://127.0.0.1:8080/nginx-health` | `frontend-edge`, `public-edge` | `${KAPY_HTTP_BIND:-127.0.0.1}:${KAPY_HTTP_PORT:-8088}:8080` |

### 4.2 Networks & Named Volumes

- **7 Networks** (strictly segmented):
  - `kaly-data` (`internal: true`): Kaly PG, Redis, migrate, gateway, worker.
  - `kapy-data` (`internal: true`): Kapy PG, migrate, backend.
  - `app-edge` (`internal: true`): `kapy-backend` -> `kaly-gateway`.
  - `kapy-internal` (`internal: true`): `kaly-worker` -> `kapy-backend` (`/internal/kaly/*`).
  - `frontend-edge` (`internal: true`): `kapy-frontend` -> `kapy-backend`.
  - `worker-egress` (bridge): `kaly-worker` outbound calls to external LLM/sandbox providers.
  - `public-edge` (bridge): `kapy-frontend` host port publishing only.
- **6 Named Volumes**:
  - `kaly_pg_data` -> `kaly-postgres:/var/lib/postgresql/data`
  - `kaly_redis_data` -> `kaly-redis:/data`
  - `kapy_pg_data` -> `kapy-postgres:/var/lib/postgresql/data`
  - `kaly_artifacts_data` -> shared between `kaly-gateway` and `kaly-worker` at `/var/lib/kaly/artifacts`
  - `kaly_worker_machines_data` -> `kaly-worker:/var/lib/kaly/machines`
  - `kaly_worker_oar_data` -> `kaly-worker:/var/lib/kaly/harness-sessions`
- **Graceful Shutdown & Restart Policies**:
  - `kaly-gateway`: `stop_grace_period: 30s`, `restart: unless-stopped`
  - `kaly-worker`: `stop_grace_period: 45s`, `KALY_WORKER_DRAIN_GRACE_SECONDS: 35`, `restart: unless-stopped`
  - `kapy-backend`: `stop_grace_period: 25s`, `restart: unless-stopped`
  - `kapy-frontend`, DBs, Redis: `restart: unless-stopped`
  - `kaly-migrate`, `kapy-migrate`: `restart: "no"`
- **Least-Privilege Env Distribution**:
  - `kaly-gateway` receives `KALY_MODE=gateway`, `KALY_INTEGRATION=kapy`, `KALY_API_TOKEN`, `KAPY_INTEGRATION_ARTIFACT_*` (shared `KAPY_INTEGRATION_ARTIFACT_SIGNING_SECRET`, `local_fs`, `/var/lib/kaly/artifacts`, `http://kaly-gateway:8000`) — and does NOT receive `KAPY_INTEGRATION_INTERNAL_TOKEN` or Kapy DB credentials.
  - `kaly-worker` receives `KALY_MODE=worker`, `KALY_INTEGRATION=kapy`, `KALY_WORKER_HEALTH_FILE=/var/run/kaly/worker-healthy`, `KALY_TRANSPORTD_BINARY=/usr/local/bin/kaly-transportd`, `KALY_MACHINE_LOCAL_ROOT=/var/lib/kaly/machines`, `KALY_MACHINE_OAR_SESSIONS_ROOT=/var/lib/kaly/harness-sessions`, `KAPY_INTEGRATION_BASE_URL=http://kapy-backend:8001`, `KAPY_INTEGRATION_INTERNAL_TOKEN=${KAPY_INTERNAL_TOKEN:?...}`, and `KAPY_INTEGRATION_ARTIFACT_*`.
  - `kapy-backend` receives `KAPY_DATABASE_URL`, `KAPY_KALY_BASE_URL=http://kaly-gateway:8000`, `KAPY_KALY_API_TOKEN=${KALY_API_TOKEN:?...}`, `KAPY_INTERNAL_TOKEN=${KAPY_INTERNAL_TOKEN:?...}`, `KAPY_SECRET_ENCRYPTION_KEY`, optional `KAPY_WEB_TOKEN`.

### 4.3 Fail-Closed Secrets, `.env.example` & `deploy/scripts/init-env.sh`

- `compose.yaml` enforces required secret interpolation with `${VAR:?Run ./deploy/scripts/init-env.sh first}` for a single canonical set of 6 host `.env` secrets:
  - `KALY_POSTGRES_PASSWORD`
  - `KAPY_POSTGRES_PASSWORD`
  - `KALY_API_TOKEN`
  - `KAPY_INTERNAL_TOKEN`
  - `KAPY_SECRET_ENCRYPTION_KEY`
  - `KAPY_INTEGRATION_ARTIFACT_SIGNING_SECRET`
- `.env.example` documents every variable (network bind/port, DB names/users/passwords, concurrency, tokens, encryption key, optional `KAPY_WEB_TOKEN`) with production guidance. The 6 required secrets are left intentionally empty (`KALY_API_TOKEN=`, etc.) so copying `.env.example` directly without generating real secrets still fails closed via `${VAR:?...}`.
- `deploy/scripts/init-env.sh`:
  - Bash strict mode (`set -euo pipefail`).
  - Idempotent: if target `.env` already exists (unless `--force` is passed), exits `0` without overwriting existing secrets.
  - Creates `.env` with `umask 077` (`0600` permissions) using `openssl rand -hex 32` (with a single `python3 -c 'import secrets; print(secrets.token_hex(32))'` fallback) for all 6 required secrets. Leaves `KAPY_WEB_TOKEN=` empty by default (or accepts `--with-web-token` to generate one).

---

## 5. Runtime Integration Fixes Uncovered at the Cross-Service Boundary

Live inspection of the merged codebases revealed two cross-service contract mismatches when `apps/kaly/server` runs with `KALY_INTEGRATION=kapy`. Both are resolved cleanly across 3 production files with zero new public SPI exports:

1. **Composed `KapyArtifactStore` breaks `LocalFsArtifactStore` checks in Kaly**:
   - `KapyArtifactStore` wraps `LocalFsArtifactStore` in `self._store` rather than subclassing it. All five Kaly consumers (`routes_governance.py`, `machine_rpc.py`, `snapshots.py`, `tools.py`, `artifacts_proxy.py`) check `isinstance(store, LocalFsArtifactStore)`, causing `PUT/GET /v3/artifacts/blob/{token}` (`404`), snapshot upload/restore (`404`), and `DELETE /v3/snapshots/{id}` (`deleted=False, supported=False`) to fail under `KALY_INTEGRATION=kapy`.
   - **Fix**: Expose a read-only property `local_fs_store -> LocalFsArtifactStore | None` on `KapyArtifactStore` (`packages/kapy_integration/src/kapy_integration/artifact_store.py`, returning `self._store` under `local_fs` and `None` under `s3`). In `apps/kaly/server/src/kaly/app.py`, unwrap `local_fs_store` once at runtime assembly (`create_worker_runtime` and `create_app`) before injecting `artifact_store` into downstream components, while retaining the original `KapyArtifactStore` on `_RuntimeInfra.integration.artifact_store` and `app.state.integration` for cleanup and inspection.
2. **Kapy `provider.kind` and string `harness` wire shape mismatch**:
   - Kapy's `/internal/kaly/wake-admission` emits `runtime_config["provider"]["kind"]` (without `"type"`) and string `runtime_config["harness"]` (without `"harness_type"`), whereas Kaly core (`loop/runner.py`, `loop/checkpoint.py`, `transport/llm_proxy.py`, `spi/standalone.py`) reads `provider.type` and `harness_type`.
   - **Fix**: Normalize once at the SPI boundary in `KapyAdmissionProvider.admit()` (`packages/kapy_integration/src/kapy_integration/admission.py`): if `runtime_config["provider"]` is a mapping containing `"kind"` without `"type"`, shallow-copy with `"type": provider["kind"]`; if `runtime_config["harness"]` is a non-empty string without `"harness_type"`, add `"harness_type": harness`. Preserve original `"kind"` and `"harness"` keys and Kapy's `config_hash` verbatim; keep Kaly core loop modules untouched.

---

## 6. Live Production E2E Verification Suite (`deploy/scripts/e2e_compose_verify.py`)

Self-contained Python 3.12+ script (PEP 723 metadata header for `uv run deploy/scripts/e2e_compose_verify.py`, depending on `httpx` and `websockets`) verifying a live running Compose stack strictly through Nginx (`http://127.0.0.1:${KAPY_HTTP_PORT:-8088}`), plus Docker topology invariants via `docker inspect` / `docker exec`:

1. **Topology & Isolation Invariants**:
   - All 7 long-running services report Docker health status `healthy`; both `kaly-migrate` and `kapy-migrate` exited with code `0`.
   - `kaly-worker`: `/proc/net/tcp` and `/proc/net/tcp6` contain zero sockets in LISTEN state (`0A`); `python -c "import opensol, kaly, kapy_integration; from kaly.spi.loader import load_integration; print(load_integration('kapy').name)"` succeeds; `kaly-transportd --help` exits `0`.
   - `kapy-backend`: `import kaly` and `import kapy_integration` both raise `ModuleNotFoundError`.
   - `kaly-gateway`, `kaly-worker`, `kapy-backend`, `kaly-postgres`, `kaly-redis`, `kapy-postgres` have zero published host ports; only `kapy-frontend` publishes container port `8080`.
2. **Frontend SPA & Readiness Probes (via Nginx)**:
   - `GET /` returns `200` Vue SPA HTML with security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) and `Cache-Control: no-cache`; referenced `/assets/*.js` and `/assets/*.css` return `200` with `immutable` `Cache-Control`.
   - `GET /api/healthz` returns `200` (`status == "ok"`).
   - `GET /api/readyz?check_kaly=true` returns `200` (`checks.database == "ok"`, `checks.kaly == "ok"`).
3. **Ephemeral Mock OpenAI Server on `worker-egress` (cleaned up in `finally`)**:
   - Launches a lightweight `python:3.12-slim` container attached to `<compose_project>_worker-egress` implementing `/v1/chat/completions` (both SSE `stream=true` and non-streaming JSON responses, echoing deterministic replies and supporting optional tool call / prompt-driven responses).
   - Always stopped and removed in `finally`.
4. **Full Multi-Container Functional Loop (strictly through Nginx `/api/*` & `WS /api/stream`)**:
   - Creates Kapy Provider pointing to the ephemeral mock OpenAI container (verifies `api_key_ref` is encrypted/masked in `GET /api/providers`, never returning plaintext).
   - Creates Machine Profile (`backend="local"`, `transport_dial_mode="local_uds"`).
   - Creates 2 Agents: `agent-a` (with a gated tool policy) and `agent-b`.
   - Creates ResourceGroup, Channel (verifies auto-created Kapy bookmark in `GET /api/bookmarks`), and 2 Member Threads (`agent-a`, `agent-b`).
   - Connects `WS /api/stream` through Nginx, subscribes to `channel:<id>`, and verifies `replay_end`.
   - **Direct Machine E2E across split `gateway -> Redis RPC -> worker` (`OpenSolMachineBackend` + Go `kaly-transportd`)**:
     - `POST /api/resource-groups/{group_id}/machines` -> mount onto thread (`POST /api/threads/{tid}/machines`) -> `exec` (`echo hello-prod`) -> `files/write` + `files/list` + `files/read` + `files/upload` + `files/download` -> `keep-awake` -> `snapshots` create + `DELETE /api/snapshots/{id}`.
   - **Live Agent Turn E2E across ALL containers**:
     - `POST /api/channels/{id}/deliver` -> `kaly-worker` claims via PG `SKIP LOCKED` -> calls `kapy-backend /internal/kaly/wake-admission` (`kapy-integration`) -> calls mock LLM -> streams `ephemeral_delta` & commits `ChannelMessage` -> received on `WS /api/stream` through Nginx as `live_event`.
     - Disconnects WS and reconnects with `after_seq` -> verifies lossless replay with zero duplication.
     - Verifies `POST /api/messages/search`, `POST /api/resource-groups/{id}/credits` (`auto_wake_paused` toggle & restore), and `PATCH /api/agents/{id}` changing `active_snapshot_hash` -> next turn emits a `config_changed` thread event (`GET /api/threads/{tid}/events`).
   - **Stage 2 `retire` & Stage 3 `tombstone`**:
     - `POST /api/resource-groups/{id}/retire` -> verifies channel rejects new `deliver` calls (read-only) and polls `GET /api/machines/{id}` until Worker Leader GC transitions the owned machine `retired -> destroyed`.
     - `POST /api/tombstones` (`scope_type="resource_group"`) -> verifies Stage 3 tombstone fencing and automatic Kapy bookmark deletion (`GET /api/bookmarks`).

---

## 7. Operator Documentation (`deploy/README.md`)

Concise reference documenting the 9-service architecture, network segmentation, secret bootstrapping (`./deploy/scripts/init-env.sh`), production startup/shutdown (`docker compose up -d --build` / `docker compose down`), image verification commands, and running `deploy/scripts/e2e_compose_verify.py`.
