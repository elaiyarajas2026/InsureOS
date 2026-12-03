"""InsureOS API entrypoint."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agents.runtime.pii import install_log_filter
from app.api.routers import acquisition, engine, entities, runtime, servicing
from app.config import get_settings
from app.db import get_engine, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    install_log_filter()
    await init_db()
    yield
    await get_engine().dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Multi-agent insurance platform - core insurance mock engine and governed agent runtime.",
        lifespan=lifespan,
    )
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.include_router(engine.router, prefix=settings.api_prefix)  # composite routes first (e.g. /customers/{id}/360)
    app.include_router(runtime.router, prefix=settings.api_prefix)  # before CRUD so /hitl-tasks/{id}/resolve etc. win
    app.include_router(acquisition.router, prefix=settings.api_prefix)
    app.include_router(servicing.router, prefix=settings.api_prefix)
    app.include_router(entities.router, prefix=settings.api_prefix)

    @app.get("/health", tags=["System"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
