"""Application settings (environment-driven)."""
from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

API_ROOT = Path(__file__).resolve().parent.parent  # apps/api
REPO_ROOT = API_ROOT.parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=API_ROOT / ".env", extra="ignore")

    app_name: str = "InsureOS API"
    environment: str = "development"
    api_prefix: str = "/api/v1"
    database_url: str = f"sqlite+aiosqlite:///{API_ROOT / 'insureos.db'}"
    sql_echo: bool = False
    cors_origins: list[str] = ["http://localhost:3000"]

    knowledge_base_dir: Path = REPO_ROOT / "data" / "knowledge_base"

    seed: int = 42
    seed_as_of: date | None = None

    # LLM provider configuration. No key => deterministic MOCK mode (SPEC §7).
    llm_provider: str | None = None  # "anthropic" | "openai" | "gemini" | "mock"; default: first configured key
    llm_model: str | None = None  # default per provider (see agents/runtime/llm.py)
    llm_timeout_sec: float = 60.0
    llm_max_repair_attempts: int = 1
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    gemini_api_key: str | None = None

    # Governance thresholds (shared with KB GOV-AUTH)
    hitl_confidence_threshold: float = 0.80

    # Event bus / orchestration (SPEC §5.1)
    auto_orchestration: bool = True
    event_dispatch_mode: str = "inline"  # "inline" (dispatch after commit, awaited) | "background" (asyncio task)


@lru_cache
def get_settings() -> Settings:
    return Settings()
