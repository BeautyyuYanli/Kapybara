"""Alembic migration environment for Kapy's independent lightweight database.

Completely isolated from apps/voltagent/server/migrations/. Stores only
Kapy-owned product configuration and lightweight UI bookmarks, never
duplicating VoltAgent messages, thread events, checkpoints, or machine runtime
records.

Database URL resolution precedence (highest to lowest):
1. Explicit ``sqlalchemy.url`` configured on Alembic ``Config`` (e.g. from
   programmatic callers or tests). ``alembic.ini`` leaves this blank by default.
2. ``KAPY_DATABASE_URL`` environment variable (standard CLI / production usage).
3. ``KapySettings().database_url`` default (local SQLite fallback).
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from kapy.config import KapySettings
from kapy.storage import normalize_sync_database_url, target_metadata

config = context.config
if (
    config.config_file_name is not None
    and config.file_config is not None
    and config.file_config.has_section("loggers")
):
    fileConfig(config.config_file_name)


def _resolve_sync_url() -> str:
    """Resolve and normalize the synchronous migration database URL.

    Honors explicit Alembic ``sqlalchemy.url`` first so programmatic runs
    cannot be hijacked by an ambient ``KAPY_DATABASE_URL``, falling back to
    ``KAPY_DATABASE_URL`` (when ``alembic.ini`` leaves ``sqlalchemy.url`` blank)
    and finally ``KapySettings().database_url``.
    """
    raw_url = (
        (config.get_main_option("sqlalchemy.url") or "").strip()
        or (os.environ.get("KAPY_DATABASE_URL") or "").strip()
        or KapySettings().database_url
    )
    return normalize_sync_database_url(raw_url)


def run_migrations_offline() -> None:
    """Run migrations in offline SQL-emitting mode."""
    url = _resolve_sync_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live synchronous database connection."""
    url = _resolve_sync_url()
    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
