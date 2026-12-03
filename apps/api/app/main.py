"""InsureOS API entrypoint."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routers import engine, entities
from app.config import get_settings
from app.db import get_engine, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    yield
    await get_engine().dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Multi-agent insurance platform - Core Insurance Mock Engine (Phase 1).",
        lifespan=lifespan,
    )
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.include_router(engine.router, prefix=settings.api_prefix)  # composite routes first (e.g. /customers/{id}/360)
    app.include_router(entities.router, prefix=settings.api_prefix)

    @app.get("/health", tags=["System"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
