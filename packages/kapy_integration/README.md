# `packages/kapy_integration` — Kapy Outbound SPI Package for VoltAgent

Independent Python package implementing VoltAgent's Outbound SPI `Protocol`s ([design/voltagent_kapy_integration/README.md](../../design/voltagent_kapy_integration/README.md)).

- Loaded dynamically by `apps/voltagent/server` at startup via `VOLTAGENT_INTEGRATION=kapy` (entry point group `voltagent.integrations`).
- Imports only `voltagent.spi.protocols` types for static verification with `pyrefly`.
- Never imports `apps/kapy/backend` code and never accesses VoltAgent or Kapy databases directly; communicates with Kapy backend exclusively via internal HTTP contracts (`KAPY_INTEGRATION_BACKEND_URL`).
