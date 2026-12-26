"""Kaly standalone persistent agent runtime package (API v3).

Owns the host-agnostic FastAPI gateway (/v3/* and standard SSE
GET /v3/threads/{id}/stream), portless worker execution pool, PG SKIP LOCKED
outbound callback worker, SQLModel/Alembic PostgreSQL state (13 tables),
Redis wake/SSE fan-out, direct Tier-1 OpenSOL Machine runtime, and built-in
config-driven / SPI integration boundary.
"""
