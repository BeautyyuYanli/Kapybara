# `apps/kapy` — Kapy Full-Stack Product App

Minimal full-stack web application implementing [design/kapy/](../../design/kapy/README.md) to expose Kaly's core capabilities (API v3) cleanly:

- [`backend/`](./backend/pyproject.toml): Python **FastAPI** service (`uv` + `pyrefly`) with its own optional independent database (**SQLModel + Alembic**). Connects to `apps/kaly/server` strictly as an **external HTTP (`/v3/*`) + WebSocket (`WS /v3/stream`) service** (`KAPY_KALY_BASE_URL` + `KAPY_KALY_API_TOKEN`) — zero imports of `kaly` internals and zero direct access to Kaly's PostgreSQL or Redis.
- [`frontend/`](./frontend/README.md): **Vue 3** + Vite + TypeScript SPA communicating exclusively with `apps/kapy/backend`.
- [`daemon/`](./daemon/README.md): Kapy's Machine-side **Go** executable (`kapy`, subcommand `kapy daemon`) embedding the host-agnostic [`packages/kaly-machine`](../../packages/kaly-machine/README.md) library so Machine containers and workers execute `kapy` rather than a Kaly-branded binary.
