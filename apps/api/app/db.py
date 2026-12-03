"""Async SQLAlchemy engine/session management (SQLite + PostgreSQL compatible)."""
from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import JSON, MetaData, Numeric, event
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

# Portable column types
JSONType = JSON().with_variant(JSONB(), "postgresql")
EMBEDDING_DIM = 384
# pgvector on PostgreSQL; JSON list elsewhere (similarity computed in Python - identical math).
EmbeddingType = JSON().with_variant(Vector(EMBEDDING_DIM), "postgresql")
Money = Numeric(14, 2, asdecimal=False)

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def configure(database_url: str | None = None, echo: bool | None = None) -> AsyncEngine:
    """(Re)configure the global engine. Tests call this with a temp database URL."""
    global _engine, _sessionmaker
    settings = get_settings()
    url = database_url or settings.database_url
    _engine = create_async_engine(url, echo=settings.sql_echo if echo is None else echo)
    if url.startswith("sqlite"):

        @event.listens_for(_engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        configure()
    assert _engine is not None
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        configure()
    assert _sessionmaker is not None
    return _sessionmaker


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency."""
    async with get_sessionmaker()() as session:
        yield session


async def init_db(drop: bool = False) -> None:
    import app.models  # noqa: F401  (register all tables)

    async with get_engine().begin() as conn:
        if conn.dialect.name == "postgresql":
            await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        if drop:
            await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
