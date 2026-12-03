"""Seed orchestration: (re)create schema, generate synthetic data, index the knowledge base."""
from __future__ import annotations

import time as _time
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app import models as m
from app.config import get_settings
from app.db import Base, get_sessionmaker, init_db
from app.knowledge.loader import index_knowledge_base
from app.seed.generator import SeedConfig, SeedGenerator


class AlreadySeededError(RuntimeError):
    pass


async def seed_database(
    *, seed: int | None = None, as_of: date | None = None, reset: bool = True, kb_dir: Path | None = None,
    config: SeedConfig | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    seed = settings.seed if seed is None else seed
    as_of = as_of or settings.seed_as_of or date.today()
    kb_dir = kb_dir or settings.knowledge_base_dir
    started = _time.perf_counter()

    await init_db(drop=reset)
    sm = get_sessionmaker()
    if not reset:
        async with sm() as session:
            if (await session.execute(select(func.count()).select_from(m.Customer))).scalar_one():
                raise AlreadySeededError("database already contains data; re-run with reset=True (--reset) to rebuild")

    gen = SeedGenerator(seed, as_of, config)
    result = gen.generate()
    async with sm() as session:
        # Insert table-by-table in FK dependency order (models declare FKs without relationship()).
        by_table: dict[str, list[Any]] = {}
        for row in result.rows:
            by_table.setdefault(row.__table__.name, []).append(row)
        for table in Base.metadata.sorted_tables:
            if table.name in by_table:
                session.add_all(by_table[table.name])
                await session.flush()
        session.add_all(m.IdSequence(name=k, next_value=v) for k, v in result.sequences.items())
        await session.flush()
        kb_stats = await index_knowledge_base(session, kb_dir, id_factory=gen.uid)
        await session.commit()

        counts = {}
        for name, table in sorted(Base.metadata.tables.items()):
            counts[name] = (await session.execute(select(func.count()).select_from(table))).scalar_one()

    return {
        "seed": seed,
        "as_of": as_of.isoformat(),
        "elapsed_sec": round(_time.perf_counter() - started, 2),
        "counts": counts,
        "knowledge_base": kb_stats,
        "demo_scenarios": result.manifest,
    }
