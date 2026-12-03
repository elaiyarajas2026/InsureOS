"""Acquisition workflow endpoints beyond CRUD: binding a presented quote starts Policy Setup (Agent 1)."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.agents.runtime.events import bus
from app.db import get_session
from app.models.base import new_id, utcnow
from app.schemas import core as s
from app.schemas.enums import EventType, PaymentPlan, QuoteStatus

router = APIRouter(tags=["Quotes"])


class BindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_plan: PaymentPlan | None = None  # defaults to the quoted plan


class BindResponse(BaseModel):
    quote: s.QuoteRead
    trace_id: str
    event_id: str
    policy: s.PolicyRead | None = None


@router.post("/quotes/{quote_id}/bind", response_model=BindResponse, summary="Bind a presented quote")
async def bind_quote(quote_id: str, body: BindRequest | None = None, session: AsyncSession = Depends(get_session)):
    """Mark the quote BOUND, decline its sibling packages and emit QUOTE_BOUND (-> Agent 1 Policy Setup)."""
    body = body or BindRequest()
    q = (await session.execute(select(m.Quote).where((m.Quote.id == quote_id) | (m.Quote.quote_number == quote_id))
                               .with_for_update())).scalar_one_or_none()
    if q is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"quote {quote_id} not found")
    if q.status != QuoteStatus.PRESENTED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"quote {q.quote_number} is {q.status}, only PRESENTED quotes can be bound")
    if q.valid_until < date.today():
        raise HTTPException(status.HTTP_409_CONFLICT, f"quote {q.quote_number} expired on {q.valid_until}")
    q.status, q.bound_at = QuoteStatus.BOUND, utcnow()
    if q.submission_id:
        await session.execute(update(m.Quote).where(
            m.Quote.submission_id == q.submission_id, m.Quote.id != q.id, m.Quote.status == QuoteStatus.PRESENTED)
            .values(status=QuoteStatus.DECLINED))
    trace = await bus.trace_for(session, q.id, q.submission_id) or new_id()
    ev = await bus.emit(session, EventType.QUOTE_BOUND, source="api:quotes", trace_id=trace, entity_type="quote",
                        entity_id=q.id, payload={"quote_number": q.quote_number,
                                                 "payment_plan": str(body.payment_plan) if body.payment_plan else None})
    await session.commit()
    event_id, qid = ev.id, q.id
    await bus.dispatch([event_id])  # inline mode: Agent 1 has run when this returns

    session.expire_all()
    q = await session.get(m.Quote, qid)
    policy = (await session.execute(select(m.Policy).where(m.Policy.quote_id == qid))).scalar_one_or_none()
    return BindResponse(quote=s.QuoteRead.model_validate(q), trace_id=trace, event_id=event_id,
                        policy=s.PolicyRead.model_validate(policy) if policy else None)
