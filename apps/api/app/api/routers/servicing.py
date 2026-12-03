"""Servicing & retention workflow endpoints (Phase 4).

* `POST /customers/{id}/messages` - a policyholder message (portal chat, email, SMS, voice transcript) becomes a
  CUSTOMER_MESSAGE_RECEIVED event; Agent 5 answers it (inline dispatch returns the reply).
* `POST /customers/{id}/life-events` - a CRM/webhook life event becomes LIFE_EVENT_DETECTED -> Agent 4.
* `POST /renewals/sweep` - the T-90 renewal churn batch (-> Agent 2 per due policy).
"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.agents.renewal_sweep import SweepReport, run_renewal_sweep
from app.agents.runtime.events import bus
from app.core.cross_sell import merge_life_events
from app.db import get_session
from app.models.base import new_id
from app.models.governance import AgentRun
from app.schemas.enums import AgentId, EventType, LifeEventType

router = APIRouter()


async def _customer(session: AsyncSession, key: str) -> m.Customer:
    c = (await session.execute(select(m.Customer).where((m.Customer.id == key) | (m.Customer.customer_number == key)))).scalar_one_or_none()
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"customer {key} not found")
    return c


async def _run_for(session: AsyncSession, event_id: str, agent_id: AgentId) -> AgentRun | None:
    session.expire_all()
    return (await session.execute(select(AgentRun).where(AgentRun.idempotency_key == f"{event_id}:{agent_id}"))).scalar_one_or_none()


class AgentOutcome(BaseModel):
    trace_id: str
    event_id: str
    run_id: str | None = None
    run_status: str | None = None
    requires_human_approval: bool = False
    hitl_task_id: str | None = None
    output: dict[str, Any] | None = None


def _outcome(trace: str, event_id: str, run: AgentRun | None) -> AgentOutcome:
    if run is None:  # background dispatch (or orchestration off): the agent runs asynchronously
        return AgentOutcome(trace_id=trace, event_id=event_id)
    return AgentOutcome(trace_id=trace, event_id=event_id, run_id=run.id, run_status=str(run.status),
                        requires_human_approval=bool(run.hitl_task_id), hitl_task_id=run.hitl_task_id,
                        output=(run.output_payload or {}).get("output"))


# ---------------------------------------------------------------- Agent 5
class CustomerMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=5000)
    channel: Literal["WEB_CHAT", "EMAIL", "VOICE", "SMS"] = "WEB_CHAT"
    policy_number: str | None = None
    conversation_id: str | None = Field(None, max_length=64)


@router.post("/customers/{customer_id}/messages", response_model=AgentOutcome, tags=["Servicing"],
             summary="Send a customer message to the Customer Service Agent")
async def customer_message(customer_id: str, body: CustomerMessage, session: AsyncSession = Depends(get_session)):
    """The path identifies the signed-in customer (a verified portal session per SV-END §2.1)."""
    cust = await _customer(session, customer_id)
    trace = new_id()
    ev = await bus.emit(session, EventType.CUSTOMER_MESSAGE_RECEIVED, source=f"api:{body.channel.lower()}", trace_id=trace,
                        entity_type="customer", entity_id=cust.id,
                        payload={"customer_id": cust.id, "message": body.message, "channel": body.channel,
                                 "policy_number": body.policy_number, "conversation_id": body.conversation_id})
    await session.commit()
    event_id = ev.id
    await bus.dispatch([event_id])
    return _outcome(trace, event_id, await _run_for(session, event_id, AgentId.CUSTOMER_SERVICE))


# ---------------------------------------------------------------- Agent 4
class LifeEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    life_events: list[LifeEventType] = Field(min_length=1)
    event_date: date | None = None
    source: str = Field("CRM_WEBHOOK", max_length=40)
    context: str | None = Field(None, max_length=1000)


@router.post("/customers/{customer_id}/life-events", response_model=AgentOutcome, tags=["Retention"],
             summary="Record a life event and trigger the Cross-sell Advisor")
async def life_event(customer_id: str, body: LifeEventIn, session: AsyncSession = Depends(get_session)):
    cust = await _customer(session, customer_id)
    cust.life_events = merge_life_events(cust.life_events or [], body.life_events, body.event_date or date.today(), body.source)
    if LifeEventType.NEW_HOME in body.life_events:
        cust.homeowner = True
    trace = await bus.trace_for(session, cust.id) or new_id()
    ev = await bus.emit(session, EventType.LIFE_EVENT_DETECTED, source=f"api:{body.source.lower()}", trace_id=trace,
                        entity_type="customer", entity_id=cust.id,
                        payload={"life_events": [e.value for e in body.life_events], "context": body.context,
                                 "source": body.source})
    await session.commit()
    event_id = ev.id
    await bus.dispatch([event_id])
    return _outcome(trace, event_id, await _run_for(session, event_id, AgentId.UPSELL_CROSS_SELL))


# ---------------------------------------------------------------- Agent 2 batch
class SweepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: date | None = None
    window_days: int = Field(90, ge=1, le=120)
    limit: int | None = Field(None, ge=1, le=5000)
    policy_ids: list[str] | None = None
    dry_run: bool = False


@router.post("/renewals/sweep", response_model=SweepReport, tags=["Renewals"],
             summary="Run the T-90 renewal churn sweep (Agent 2 per due policy)")
async def renewal_sweep(body: SweepRequest | None = None):
    body = body or SweepRequest()
    return await run_renewal_sweep(as_of=body.as_of, window_days=body.window_days, limit=body.limit,
                                   policy_ids=body.policy_ids, dry_run=body.dry_run)
