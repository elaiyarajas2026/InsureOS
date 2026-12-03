"""Agent runtime endpoints: agents, tools (MCP-style), retrieval, HITL queue, events, audit, traces, metrics."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.agents import registry as agents
from app.agents.runtime import audit, hitl
from app.agents.runtime.base import AgentRunError
from app.agents.runtime.events import bus
from app.agents.runtime.llm import get_llm
from app.agents.runtime.tools import ToolContext, ToolError, registry as tools
from app.db import get_session
from app.knowledge.retriever import RetrievalHit, retrieve
from app.models.base import new_id
from app.schemas import core as s
from app.schemas.agents import AGENT_CONTRACTS
from app.schemas.enums import AgentRunStatus, EventType, HITLStatus, KBCategory, LineOfBusiness, StaffRole

router = APIRouter()


# ---------------------------------------------------------------- agents
class AgentDescriptor(BaseModel):
    agent_id: str
    name: str
    domain: str
    delivery_phase: int
    implemented: bool
    reviewer_role: StaffRole
    triggers: list[EventType]
    allowed_tools: list[str]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


@router.get("/agents", response_model=list[AgentDescriptor], tags=["Agents"])
async def list_agents():
    out = []
    for aid, info in agents.CATALOG.items():
        impl = agents.get_agent(aid)
        cin, cout = AGENT_CONTRACTS[aid]
        out.append(AgentDescriptor(agent_id=aid, name=info.name, domain=info.domain, delivery_phase=info.delivery_phase,
                                   implemented=impl is not None, reviewer_role=info.reviewer_role,
                                   triggers=list(info.triggers), allowed_tools=sorted(impl.allowed_tools) if impl else [],
                                   input_schema=cin.model_json_schema(), output_schema=cout.model_json_schema()))
    return out


class RunRequest(BaseModel):
    input: dict[str, Any]
    trace_id: str | None = None
    idempotency_key: str | None = Field(None, max_length=160)


@router.post("/agents/{agent_id}/run", tags=["Agents"])
async def run_agent(agent_id: str, req: RunRequest) -> dict[str, Any]:
    agent = agents.get_agent(agent_id)
    if agent is None:
        if agent_id in agents.CATALOG:
            raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED,
                                f"{agent_id} is scheduled for Phase {agents.CATALOG[agent_id].delivery_phase}")
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown agent {agent_id}")
    try:
        result = await agent.run(req.input, trigger="api", trace_id=req.trace_id, idempotency_key=req.idempotency_key)
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.errors(include_url=False)) from exc
    except AgentRunError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            {"message": str(exc), "run_id": exc.run_id, "trace_id": exc.trace_id}) from exc
    return result.model_dump(mode="json")


# ---------------------------------------------------------------- tools (MCP-style)
@router.get("/tools", tags=["Tools"])
async def list_tools() -> dict[str, Any]:
    return {"tools": tools.list_tools()}


@router.post("/tools/{name}/call", tags=["Tools"])
async def call_tool(name: str, arguments: dict[str, Any], session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Invoke a read-only tool directly (debugging / UI). State-changing tools only run inside governed agent runs."""
    try:
        spec = tools.get(name)
    except ToolError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if spec.side_effects:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"{name} changes state; it can only run inside an agent run")
    ctx = ToolContext(session, trace_id=new_id(), agent_id="api", phase="api")
    try:
        out = await tools.call(ctx, name, arguments)
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.errors(include_url=False)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return {"content": out.model_dump(mode="json"), "record": ctx.records[-1].model_dump(mode="json")}


# ---------------------------------------------------------------- retrieval
@router.get("/knowledge/retrieve", response_model=list[RetrievalHit], tags=["Knowledge Base"])
async def kb_retrieve(
    q: str = Query(min_length=3), k: int = Query(5, ge=1, le=20), category: KBCategory | None = None,
    line_of_business: LineOfBusiness | None = None, doc_code: list[str] | None = Query(None),
    session: AsyncSession = Depends(get_session),
):
    return await retrieve(session, q, k=k, category=category, line_of_business=line_of_business, doc_codes=doc_code)


# ---------------------------------------------------------------- HITL queue
@router.get("/hitl/queue", response_model=s.Page[s.HITLTaskRead], tags=["HITL"])
async def hitl_queue(
    assigned_role: StaffRole | None = None, agent_id: str | None = None, status_: HITLStatus = Query(HITLStatus.PENDING, alias="status"),
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), session: AsyncSession = Depends(get_session),
):
    stmt = select(m.HITLTask).where(m.HITLTask.status == status_)
    if assigned_role:
        stmt = stmt.where(m.HITLTask.assigned_role == assigned_role)
    if agent_id:
        stmt = stmt.where(m.HITLTask.agent_id == agent_id)
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    prio = case({"URGENT": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}, value=m.HITLTask.priority)
    rows = (await session.execute(stmt.order_by(prio, m.HITLTask.sla_due_at, m.HITLTask.task_number)
                                  .limit(limit).offset(offset))).scalars().all()
    return s.Page[s.HITLTaskRead](items=[s.HITLTaskRead.model_validate(r) for r in rows], total=total, limit=limit,
                                  offset=offset)


class ResolveRequest(BaseModel):
    decision: HITLStatus
    reviewer_id: str
    feedback: str | None = None
    modified_payload: dict[str, Any] | None = None


class ResolveResponse(BaseModel):
    task: s.HITLTaskRead
    resume_run_id: str | None
    executed_actions: list[dict[str, Any]] | None


@router.post("/hitl-tasks/{task_id}/resolve", response_model=ResolveResponse, tags=["HITL"])
async def resolve_task(task_id: str, req: ResolveRequest):
    try:
        res = await hitl.resolve(task_id, decision=req.decision, reviewer_id=req.reviewer_id, feedback=req.feedback,
                                 modified_payload=req.modified_payload)
    except hitl.HITLError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except AgentRunError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            {"message": str(exc), "run_id": exc.run_id}) from exc
    return ResolveResponse(task=s.HITLTaskRead.model_validate(res.task), resume_run_id=res.resume_run_id,
                           executed_actions=res.executed)


@router.get("/hitl/feedback", tags=["HITL"])
async def hitl_feedback(agent_id: str, task_type: str | None = None, limit: int = Query(5, ge=1, le=50),
                        session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    return await hitl.feedback_examples(session, agent_id, task_type, limit)


# ---------------------------------------------------------------- events & orchestration
class EmitRequest(BaseModel):
    event_type: EventType
    entity_type: str | None = None
    entity_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None


@router.post("/events", response_model=s.PlatformEventRead, status_code=status.HTTP_201_CREATED, tags=["Orchestration"])
async def emit_event(req: EmitRequest, session: AsyncSession = Depends(get_session)):
    """Emit a platform event (e.g. LEAD_CAPTURED from a web form). Subscribed agents run if auto-orchestration is on."""
    ev = await bus.emit(session, req.event_type, source="api", trace_id=req.trace_id or new_id(),
                        entity_type=req.entity_type, entity_id=req.entity_id, payload=req.payload)
    await session.commit()
    await bus.dispatch([ev.id])
    await session.refresh(ev)
    return s.PlatformEventRead.model_validate(ev)


@router.post("/events/{event_id}/dispatch", response_model=s.PlatformEventRead, tags=["Orchestration"])
async def redispatch_event(event_id: str):
    ev = await bus.dispatch_one(event_id)
    if ev is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"event {event_id} not found")
    return s.PlatformEventRead.model_validate(ev)


class OrchestrationMode(BaseModel):
    auto_orchestration: bool
    dispatch_mode: str = Field(pattern="^(inline|background)$")
    subscriptions: list[dict[str, str]] = Field(default_factory=list)


def _mode() -> OrchestrationMode:
    return OrchestrationMode(auto_orchestration=bus.auto_orchestration, dispatch_mode=bus.mode, subscriptions=[
        {"event_type": str(x.event_type), "agent_id": x.agent_id, "description": x.description,
         "implemented": str(agents.get_agent(x.agent_id) is not None).lower()} for x in bus.subscriptions()])


@router.get("/orchestration/mode", response_model=OrchestrationMode, tags=["Orchestration"])
async def get_mode():
    return _mode()


class ModeUpdate(BaseModel):
    auto_orchestration: bool | None = None
    dispatch_mode: str | None = Field(None, pattern="^(inline|background)$")


@router.put("/orchestration/mode", response_model=OrchestrationMode, tags=["Orchestration"])
async def set_mode(req: ModeUpdate):
    if req.auto_orchestration is not None:
        bus.auto_orchestration = req.auto_orchestration
    if req.dispatch_mode is not None:
        bus.mode = req.dispatch_mode
    return _mode()


@router.post("/orchestration/replay", tags=["Orchestration"])
async def replay() -> dict[str, int]:
    """Deliver events left EMITTED or FAILED (e.g. emitted while auto-orchestration was off)."""
    return {"dispatched": await bus.replay_pending()}


# ---------------------------------------------------------------- audit, traces, metrics
@router.get("/audit-logs/verify", tags=["Governance"])
async def verify_audit(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    r = await audit.verify_chain(session)
    return {"valid": r.valid, "entries_checked": r.entries_checked, "first_invalid_sequence": r.first_invalid_sequence,
            "reason": r.reason, "head_hash": r.head_hash}


class Trace(BaseModel):
    trace_id: str
    runs: list[s.AgentRunRead]
    events: list[s.PlatformEventRead]
    hitl_tasks: list[s.HITLTaskRead]
    audit: list[s.AuditLogRead]


@router.get("/traces/{trace_id}", response_model=Trace, tags=["Governance"])
async def get_trace(trace_id: str, session: AsyncSession = Depends(get_session)):
    async def rows(stmt):
        return (await session.execute(stmt)).scalars().all()

    runs = await rows(select(m.AgentRun).where(m.AgentRun.trace_id == trace_id).order_by(m.AgentRun.started_at))
    if not runs:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"trace {trace_id} not found")
    return Trace(
        trace_id=trace_id, runs=[s.AgentRunRead.model_validate(r) for r in runs],
        events=[s.PlatformEventRead.model_validate(e) for e in await rows(
            select(m.PlatformEvent).where(m.PlatformEvent.trace_id == trace_id).order_by(m.PlatformEvent.emitted_at))],
        hitl_tasks=[s.HITLTaskRead.model_validate(t) for t in await rows(
            select(m.HITLTask).where(m.HITLTask.trace_id == trace_id))],
        audit=[s.AuditLogRead.model_validate(a) for a in await rows(
            select(m.AgentAuditLog).where(m.AgentAuditLog.trace_id == trace_id).order_by(m.AgentAuditLog.sequence_no))],
    )


@router.get("/observability/metrics", tags=["Governance"])
async def metrics(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    R = m.AgentRun
    per_agent = (await session.execute(select(
        R.agent_id, func.count(), func.avg(R.latency_ms), func.avg(R.confidence_score),
        func.sum(case((R.status == AgentRunStatus.PENDING_APPROVAL, 1), else_=0)),
        func.sum(case((R.status == AgentRunStatus.FAILED, 1), else_=0)),
        func.sum(case((R.llm_fallback_used.is_(True), 1), else_=0)),
        func.sum(R.prompt_tokens), func.sum(R.completion_tokens),
    ).group_by(R.agent_id).order_by(R.agent_id))).all()
    hitl_counts = dict((await session.execute(select(m.HITLTask.status, func.count()).group_by(m.HITLTask.status))).all())
    llm = get_llm()
    return {
        "llm": {"provider": llm.provider, "model": llm.model},
        "agents": [{"agent_id": a, "runs": n, "avg_latency_ms": round(lat or 0, 1), "avg_confidence": round(conf or 0, 4),
                    "escalated": int(esc or 0), "failed": int(fail or 0), "llm_fallbacks": int(fb or 0),
                    "prompt_tokens": int(pt or 0), "completion_tokens": int(ct or 0),
                    "escalation_rate": round((esc or 0) / n, 4) if n else 0.0} for a, n, lat, conf, esc, fail, fb, pt, ct in per_agent],
        "hitl": {str(k): v for k, v in hitl_counts.items()},
    }
