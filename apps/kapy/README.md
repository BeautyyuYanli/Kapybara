# `apps/kapy` — Kapy Full-Stack Product App

Independent full-stack host Web application implementing [design/kapy/](../../design/kapy/README.md) on top of Kaly's foundational Agent runtime (API v3):

- [`backend/`](./backend/pyproject.toml): Python **FastAPI** service (`uv` + `pyrefly`) with its own isolated PostgreSQL logical database (`kapy`, 6 tables, **SQLModel + Alembic**) owning Rooms, Members, Messages, Providers, Tier-1 OpenSOL Machine Profiles, and Agents. Connects to `apps/kaly/server` strictly via the standalone [`packages/kaly_client`](../../packages/kaly_client/README.md) SDK (**external HTTP `/v3/*` + SSE `GET /v3/threads/{id}/stream` + HMAC webhook verification**) — zero imports of `kaly` or `opensol` internals and zero direct access to Kaly's database or Redis.
- [`frontend/`](./frontend/README.md): **Vue 3** + Vite + TypeScript SPA communicating exclusively with `apps/kapy/backend` over HTTP and native `fetch` SSE.
