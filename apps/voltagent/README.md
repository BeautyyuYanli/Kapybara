# `apps/voltagent` — VoltAgent Standalone Persistent Agent Runtime (API v3)

Independent runtime service implementing [design/voltagent/](../../design/voltagent/README.md) (exposing HTTP `/v3/*` and `WS /v3/stream` APIs):

- [`server/`](./server/pyproject.toml): Python **FastAPI** service (`VOLTAGENT_MODE=gateway | worker | all`) with its own independent PostgreSQL database (**SQLModel + Alembic**) and independent Redis/Valkey instance, managed via **`uv` + `pyrefly`**. Loads its Outbound SPI `Protocol` implementation dynamically at startup via `VOLTAGENT_INTEGRATION` (`standalone`, any installed `voltagent.integrations` entry point, or custom `module:factory`).
- [`transportd/`](./transportd/README.md): Independent **Go** static daemon (`voltagent-transportd`) running inside a `Machine` for Tier 2 Reverse-H2-over-WS tunneling, local TCP/UDS reverse proxying, streaming `/v1/files/*`, and OAR runner control.
