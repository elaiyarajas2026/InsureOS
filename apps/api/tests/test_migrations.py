"""Alembic migrations build the same schema as the ORM models (no drift) and downgrade cleanly."""
from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

import app.models  # noqa: F401
from app.db import Base

ROOT = Path(__file__).resolve().parents[1]


def _cfg(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


def test_upgrade_matches_models_and_downgrades(tmp_path):
    path = tmp_path / "migr.db"
    url = f"sqlite+aiosqlite:///{path}"

    async def _run(fn, *a):  # env.py uses asyncio.run; run alembic in a worker thread to avoid nesting loops
        await asyncio.to_thread(fn, *a)

    asyncio.run(_run(command.upgrade, _cfg(url), "head"))
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == [], diff
    asyncio.run(_run(command.downgrade, _cfg(url), "base"))
    with engine.connect() as conn:
        tables = conn.exec_driver_sql("select name from sqlite_master where type='table'").scalars().all()
    assert set(tables) <= {"alembic_version"}
    engine.dispose()
