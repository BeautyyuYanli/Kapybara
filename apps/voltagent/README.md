# `apps/voltagent` — VoltAgent Standalone Persistent Agent Runtime (API v3)

Independent runtime service implementing [design/voltagent/](../../design/voltagent/README.md) (exposing HTTP `/v3/*` and `WS /v3/stream` APIs):

- [`server/`](./server/pyproject.toml): Python **FastAPI** service (`VOLTAGENT_MODE=gateway | worker | all`) with its own independent PostgreSQL database (**SQLModel + Alembic**) and independent Redis/Valkey instance, managed via **`uv` + `pyrefly`**. Loads its Outbound SPI `Protocol` implementation dynamically at startup via `VOLTAGENT_INTEGRATION` (`standalone`, any installed `voltagent.integrations` entry point, or custom `module:factory`).
- Machine-side Go transport library lives in [`packages/voltagent-transportd/`](../../packages/voltagent-transportd/README.md) as a pure reusable Go library (zero forced binary name) so host products such as Kapy compile and ship their own Machine executable (`apps/kapy/daemon` -> `kapy`).
