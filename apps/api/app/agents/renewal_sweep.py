"""Renewal churn batch runner (PC-CAT §5.4 cadence; SPEC Phase 4 "T-90 renewal churn batch").

Finds ACTIVE policies expiring inside the window (default 90 days), classifies each into its cadence window
(T-90 / T-60 / T-30) and emits one RENEWAL_WINDOW_REACHED event per policy, term and window. The event bus
delivers each to Agent 2. A policy is swept at most once per window per term: the dedupe key lives in the event
payload, so re-running the batch (or a crash halfway through) never double-scores or double-contacts anyone.

Run it from the API (`POST /renewals/sweep`) or the command line::

    python -m app.agents.renewal_sweep --window-days 90 --limit 50
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from app import models as m
from app.agents.runtime.events import bus
from app.core.retention import sweep_window
from app.db import get_sessionmaker
from app.models.base import new_id
from app.models.governance import AgentRun, PlatformEvent
from app.schemas.enums import AgentId, EventType, PolicyStatus

SOURCE = "batch:renewal_sweep"


class SweepItem(BaseModel):
    policy_id: str
    policy_number: str
    expiration_date: date
    days_to_expiry: int
    window: str
    status: str  # EMITTED | DUPLICATE | PLANNED (dry run)
    event_id: str | None = None
    run_id: str | None = None
    run_status: str | None = None
    churn_risk_score: float | None = None
    risk_tier: str | None = None
    automated_notice_status: str | None = None
    hitl_task_id: str | None = None


class SweepReport(BaseModel):
    as_of: date
    window_days: int
    dry_run: bool
    candidates: int
    emitted: int
    duplicates: int
    by_window: dict[str, int] = Field(default_factory=dict)
    by_tier: dict[str, int] = Field(default_factory=dict)
    hitl_tasks: int = 0
    items: list[SweepItem] = Field(default_factory=list)


def dedupe_key(policy_id: str, term_end: date, window: str) -> str:
    return f"renewal:{policy_id}:{term_end.isoformat()}:{window}"


async def run_renewal_sweep(*, as_of: date | None = None, window_days: int = 90, limit: int | None = None,
                            policy_ids: list[str] | None = None, dry_run: bool = False, process: bool = True) -> SweepReport:
    """Emit RENEWAL_WINDOW_REACHED for every due policy and (when `process`) deliver them to Agent 2 now."""
    as_of = as_of or date.today()
    sm = get_sessionmaker()
    items: list[SweepItem] = []
    async with sm() as session:
        stmt = (select(m.Policy).where(m.Policy.status == PolicyStatus.ACTIVE, m.Policy.expiration_date >= as_of,
                                       m.Policy.expiration_date <= as_of + timedelta(days=window_days))
                .order_by(m.Policy.expiration_date, m.Policy.policy_number))
        if policy_ids:
            stmt = stmt.where(m.Policy.id.in_(policy_ids))
        if limit:
            stmt = stmt.limit(limit)
        policies = (await session.execute(stmt)).scalars().all()
        for p in policies:
            days = (p.expiration_date - as_of).days
            window = sweep_window(days)
            key = dedupe_key(p.id, p.expiration_date, window)
            item = SweepItem(policy_id=p.id, policy_number=p.policy_number, expiration_date=p.expiration_date,
                             days_to_expiry=days, window=window, status="PLANNED")
            prior = (await session.execute(select(PlatformEvent.id).where(
                PlatformEvent.event_type == EventType.RENEWAL_WINDOW_REACHED, PlatformEvent.entity_id == p.id,
                PlatformEvent.payload["dedupe_key"].as_string() == key))).scalars().first()
            if prior is not None:
                item.status, item.event_id = "DUPLICATE", prior
            elif not dry_run:
                trace = await bus.trace_for(session, p.id) or new_id()
                ev = await bus.emit(session, EventType.RENEWAL_WINDOW_REACHED, source=SOURCE, trace_id=trace,
                                    entity_type="policy", entity_id=p.id,
                                    payload={"policy_number": p.policy_number, "sweep_window": window,
                                             "term_end": p.expiration_date.isoformat(), "days_to_expiry": days,
                                             "as_of": as_of.isoformat(), "dedupe_key": key})
                item.status, item.event_id = "EMITTED", ev.id
            items.append(item)
        await session.commit()

    emitted = [i.event_id for i in items if i.status == "EMITTED" and i.event_id]
    if process and emitted:
        await bus.dispatch(emitted, force=True)  # the batch always delivers, even with auto-orchestration off
    await _attach_results(items)
    report = SweepReport(as_of=as_of, window_days=window_days, dry_run=dry_run, candidates=len(items),
                         emitted=len(emitted), duplicates=sum(1 for i in items if i.status == "DUPLICATE"),
                         by_window=dict(Counter(i.window for i in items)),
                         by_tier=dict(Counter(i.risk_tier for i in items if i.risk_tier)),
                         hitl_tasks=sum(1 for i in items if i.hitl_task_id), items=items)
    return report


async def _attach_results(items: list[SweepItem]) -> None:
    keys = {f"{i.event_id}:{AgentId.RENEWAL_RECOMMENDATION}": i for i in items if i.event_id}
    if not keys:
        return
    async with get_sessionmaker()() as session:
        runs = (await session.execute(select(AgentRun).where(AgentRun.idempotency_key.in_(list(keys))))).scalars().all()
        for r in runs:
            it = keys[r.idempotency_key]
            out: dict[str, Any] = (r.output_payload or {}).get("output") or {}
            it.run_id, it.run_status = r.id, str(r.status)
            it.churn_risk_score, it.risk_tier = out.get("churn_risk_score"), out.get("risk_tier")
            it.automated_notice_status, it.hitl_task_id = out.get("automated_notice_status"), r.hitl_task_id


def _main() -> None:  # pragma: no cover - CLI wrapper
    ap = argparse.ArgumentParser(description="Run the renewal churn sweep")
    ap.add_argument("--window-days", type=int, default=90)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--as-of", type=date.fromisoformat)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    async def go():
        import app.agents  # noqa: F401  (register agents, tools, subscriptions)
        rep = await run_renewal_sweep(as_of=args.as_of, window_days=args.window_days, limit=args.limit, dry_run=args.dry_run)
        print(rep.model_dump_json(indent=2, exclude={"items"}))

    asyncio.run(go())


if __name__ == "__main__":  # pragma: no cover
    _main()
