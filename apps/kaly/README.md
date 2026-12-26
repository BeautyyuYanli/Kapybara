# `apps/kaly` — Kaly Standalone Persistent Agent Runtime (API v3)

Independent foundational persistent Agent execution service implementing [design/kaly/](../../design/kaly/README.md) (exposing HTTP `/v3/*`, standard SSE `GET /v3/threads/{id}/stream`, and durable PG Outbox webhooks):

- [`server/`](./server/pyproject.toml): Python **FastAPI** service (`KALY_MODE=gateway | worker | all`) backed by its own isolated PostgreSQL logical database (`kaly`, 13 tables, managed via **SQLModel + Alembic**) and Redis/Valkey (used strictly for lightweight wake nudges and SSE fan-out — zero Redis RPC), managed via **`uv` + `pyrefly`**. Integrates with any host platform out of the box via built-in config-driven `KALY_ADMISSION_URL` & `KALY_CALLBACK_URL`, or optional Python entry-point SPI overrides via `KALY_INTEGRATION`.
