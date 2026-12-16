"""VoltAgent standalone persistent agent runtime package (API v3).

Owns the host-agnostic FastAPI gateway (/v3/* and WS /v3/stream), worker
execution pool, SQLModel/Alembic PostgreSQL state, Redis fan-out, OpenSOL
Machine backend, Reverse-H2 server, and startup-configurable Outbound SPI
plugin boundary.
"""
