"""Test fixtures: one seeded database per test session.

Defaults to a temporary SQLite file. Set TEST_DATABASE_URL (e.g. postgresql+asyncpg://...) to run the
same suite against PostgreSQL.
"""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import httpx
import pytest

from app import db
from app.main import create_app
from app.seed.run import seed_database

AS_OF = date(2026, 12, 3)
SEED = 42


@pytest.fixture(scope="session")
def database_url(tmp_path_factory) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    path: Path = tmp_path_factory.mktemp("db") / "insureos_test.db"
    return f"sqlite+aiosqlite:///{path}"


@pytest.fixture(scope="session")
async def seeded(database_url):
    db.configure(database_url)
    summary = await seed_database(seed=SEED, as_of=AS_OF, reset=True)
    yield summary
    await db.get_engine().dispose()


@pytest.fixture
async def session(seeded):
    async with db.get_sessionmaker()() as s:
        yield s


@pytest.fixture
async def client(seeded):
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
def manifest(seeded) -> dict[str, dict[str, str]]:
    return seeded["demo_scenarios"]
