"""Storage, Alembic migration, secret management, and isolation tests for Kapy backend."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine

from kapy.storage import (
    ConflictError,
    KapyRepository,
    SecretManager,
    SecretValidationError,
    create_async_db_engine,
    create_session_maker,
    normalize_sync_database_url,
    target_metadata,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_kapy_backend_zero_coupling_to_kaly_and_opensol() -> None:
    """Assert apps/kapy/backend/src never imports kaly.*, opensol.*, or unused packages."""
    forbidden = ("kaly", "opensol", "kaly_member", "kapy_integration", "mcp_gateway")
    src_root = BACKEND_ROOT / "src"
    for py_file in src_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (
                        f"Forbidden import {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, (
                    f"Forbidden import from {node.module!r} in {py_file}"
                )


def test_alembic_upgrade_and_downgrade_all_6_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_kapy.sqlite3"
    sync_url = normalize_sync_database_url(f"sqlite+aiosqlite:///{db_file}")
    cfg = AlembicConfig(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sync_url)

    alembic_command.upgrade(cfg, "head")
    from sqlalchemy import create_engine

    eng = create_engine(sync_url)
    try:
        tables = sorted(t for t in inspect(eng).get_table_names() if t.startswith("kapy_"))
        assert tables == [
            "kapy_agents",
            "kapy_machine_profiles",
            "kapy_providers",
            "kapy_room_members",
            "kapy_room_messages",
            "kapy_rooms",
        ]
    finally:
        eng.dispose()

    alembic_command.downgrade(cfg, "base")
    eng2 = create_engine(sync_url)
    try:
        assert [t for t in inspect(eng2).get_table_names() if t.startswith("kapy_")] == []
    finally:
        eng2.dispose()


@pytest.mark.asyncio
async def test_repository_config_secrets_and_idempotent_room_messages(tmp_db_url: str) -> None:
    engine: AsyncEngine = create_async_db_engine(tmp_db_url)
    async with engine.begin() as conn:
        await conn.run_sync(target_metadata.create_all)

    secrets = SecretManager("test-passphrase-123")
    repo = KapyRepository(create_session_maker(engine), secrets)
    try:
        with pytest.raises(SecretValidationError):
            secrets.protect("enc:v1:forged")

        prov = await repo.create_provider(
            name="OpenAI", kind="openai", api_key_ref="sk-raw-secret"
        )
        assert prov.api_key_ref is not None and prov.api_key_ref.startswith("enc:v1:")
        assert secrets.resolve(prov.api_key_ref) == "sk-raw-secret"
        masked, has_key = secrets.redact(prov.api_key_ref)
        assert masked == "enc:v1:****" and has_key is True

        mp = await repo.create_machine_profile(
            name="LocalSandbox", backend="local", ownership_mode="managed"
        )
        agent = await repo.create_agent(
            name="Coder",
            provider_id=prov.id,
            model="gpt-4o",
            machine_profile_id=mp.id,
        )
        initial_hash = agent.active_snapshot_hash

        # Provider delete is blocked while referenced by agent.
        with pytest.raises(ConflictError):
            await repo.delete_provider(prov.id)

        # Deleting machine profile nulls FK and recomputes agent snapshot hash.
        await repo.delete_machine_profile(mp.id)
        reloaded = await repo.get_agent(agent.id)
        assert reloaded is not None
        assert reloaded.machine_profile_id is None
        assert reloaded.active_snapshot_hash != initial_hash

        # Room messages are monotonic and idempotent on kaly_event_id.
        room = await repo.create_room(resource_group_id="rg_1", title="Build Room")
        m1, c1 = await repo.create_room_message(
            room_id=room.room_id,
            sender_kind="agent",
            sender_id="agent:1",
            sender_name="Coder",
            body_text="Done",
            kaly_event_id="evt_abc",
        )
        m2, c2 = await repo.create_room_message(
            room_id=room.room_id,
            sender_kind="agent",
            sender_id="agent:1",
            sender_name="Coder",
            body_text="Done duplicate",
            kaly_event_id="evt_abc",
        )
        assert c1 is True and c2 is False
        assert m1.message_id == m2.message_id
        assert m1.seq == 1
    finally:
        await engine.dispose()
