"""Composite core-system endpoints: Customer 360, billing ledger, watchlist screening, pricing engine, KB, stats."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.agents.runtime.llm import get_llm
from app.config import get_settings
from app.core import pricing
from app.core.normalize import normalize
from app.db import Base, get_session
from app.knowledge.loader import keyword_search
from app.schemas import core as s
from app.schemas.enums import KBCategory, WatchlistEntityType

router = APIRouter()


# ---------------------------------------------------------------- Customer 360 (CRM + Policy Admin + Billing + Claims)
class Customer360(BaseModel):
    customer: s.CustomerRead
    policies: list[s.PolicyRead]
    billing_accounts: list[s.BillingAccountRead]
    claims: list[s.ClaimRead]
    open_service_cases: list[s.ServiceCaseRead]
    recent_interactions: list[s.InteractionRead]
    leads: list[s.LeadRead]
    quotes: list[s.QuoteRead]


@router.get("/customers/{customer_id}/360", response_model=Customer360, tags=["Customers"])
async def customer_360(customer_id: str, session: AsyncSession = Depends(get_session)):
    customer = await session.get(m.Customer, customer_id)
    if customer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"customer {customer_id} not found")

    async def rows(stmt):
        return (await session.execute(stmt)).scalars().all()

    return Customer360(
        customer=s.CustomerRead.model_validate(customer),
        policies=[s.PolicyRead.model_validate(x) for x in await rows(
            select(m.Policy).where(m.Policy.customer_id == customer_id).order_by(m.Policy.effective_date.desc()))],
        billing_accounts=[s.BillingAccountRead.model_validate(x) for x in await rows(
            select(m.BillingAccount).where(m.BillingAccount.customer_id == customer_id))],
        claims=[s.ClaimRead.model_validate(x) for x in await rows(
            select(m.Claim).where(m.Claim.customer_id == customer_id).order_by(m.Claim.loss_date.desc()))],
        open_service_cases=[s.ServiceCaseRead.model_validate(x) for x in await rows(
            select(m.ServiceCase).where(m.ServiceCase.customer_id == customer_id, m.ServiceCase.status.in_(["OPEN", "ESCALATED"])))],
        recent_interactions=[s.InteractionRead.model_validate(x) for x in await rows(
            select(m.CRMInteraction).where(m.CRMInteraction.customer_id == customer_id)
            .order_by(m.CRMInteraction.occurred_at.desc()).limit(20))],
        leads=[s.LeadRead.model_validate(x) for x in await rows(select(m.Lead).where(m.Lead.customer_id == customer_id))],
        quotes=[s.QuoteRead.model_validate(x) for x in await rows(select(m.Quote).where(m.Quote.customer_id == customer_id))],
    )


# ---------------------------------------------------------------- Billing ledger
class BillingLedger(BaseModel):
    account: s.BillingAccountRead
    installments: list[s.InstallmentRead]
    transactions: list[s.TransactionRead]


@router.get("/billing-accounts/{account_id}/ledger", response_model=BillingLedger, tags=["Billing"])
async def billing_ledger(account_id: str, session: AsyncSession = Depends(get_session)):
    acct = await session.get(m.BillingAccount, account_id)
    if acct is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"billing account {account_id} not found")
    inst = (await session.execute(select(m.BillingInstallment).where(m.BillingInstallment.billing_account_id == account_id)
                                  .order_by(m.BillingInstallment.installment_number))).scalars().all()
    txns = (await session.execute(select(m.BillingTransaction).where(m.BillingTransaction.billing_account_id == account_id)
                                  .order_by(m.BillingTransaction.posted_at))).scalars().all()
    return BillingLedger(account=s.BillingAccountRead.model_validate(acct),
                         installments=[s.InstallmentRead.model_validate(i) for i in inst],
                         transactions=[s.TransactionRead.model_validate(t) for t in txns])


# ---------------------------------------------------------------- SIU watchlist screening
class WatchlistScreenResult(BaseModel):
    entity_type: WatchlistEntityType
    query: str
    normalized: str
    matches: list[s.WatchlistRead]


@router.get("/siu/watchlist-screen", response_model=WatchlistScreenResult, tags=["SIU"])
async def watchlist_screen(
    entity_type: WatchlistEntityType, value: str = Query(min_length=2), session: AsyncSession = Depends(get_session)
):
    norm = normalize(entity_type, value)
    rows = (await session.execute(select(m.SIUWatchlistEntry).where(
        m.SIUWatchlistEntry.entity_type == entity_type, m.SIUWatchlistEntry.normalized_value == norm,
        m.SIUWatchlistEntry.active.is_(True)))).scalars().all()
    return WatchlistScreenResult(entity_type=entity_type, query=value, normalized=norm,
                                 matches=[s.WatchlistRead.model_validate(r) for r in rows])


# ---------------------------------------------------------------- Pricing engine
@router.post("/core/pricing/rate", response_model=pricing.PremiumBreakdown, tags=["Pricing Engine"])
async def rate(req: pricing.PricingRequest):
    try:
        return pricing.rate(req)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("/core/pricing/packages", response_model=list[pricing.PremiumBreakdown], tags=["Pricing Engine"])
async def rate_packages(req: pricing.PricingRequest):
    try:
        return pricing.rate_packages(req)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


# ---------------------------------------------------------------- Knowledge base
class KBDocumentDetail(s.KBDocumentRead):
    chunks: list[s.KBChunkRead]


@router.get("/knowledge/documents", response_model=list[s.KBDocumentRead], tags=["Knowledge Base"])
async def kb_documents(category: KBCategory | None = None, session: AsyncSession = Depends(get_session)):
    stmt = select(m.KBDocument).order_by(m.KBDocument.doc_code)
    if category:
        stmt = stmt.where(m.KBDocument.category == category)
    return [s.KBDocumentRead.model_validate(d) for d in (await session.execute(stmt)).scalars().all()]


@router.get("/knowledge/documents/{doc_code}", response_model=KBDocumentDetail, tags=["Knowledge Base"])
async def kb_document(doc_code: str, session: AsyncSession = Depends(get_session)):
    doc = (await session.execute(select(m.KBDocument).where(m.KBDocument.doc_code == doc_code))).scalar_one_or_none()
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"document {doc_code} not found")
    chunks = (await session.execute(select(m.KBChunk).where(m.KBChunk.document_id == doc.id)
                                    .order_by(m.KBChunk.chunk_index))).scalars().all()
    return KBDocumentDetail(**s.KBDocumentRead.model_validate(doc).model_dump(),
                            chunks=[s.KBChunkRead.model_validate(c) for c in chunks])


@router.get("/knowledge/search", response_model=list[s.KBSearchHit], tags=["Knowledge Base"])
async def kb_search(
    q: str = Query(min_length=3), category: KBCategory | None = None, doc_code: str | None = None,
    limit: int = Query(5, ge=1, le=25), session: AsyncSession = Depends(get_session),
):
    hits = await keyword_search(session, q, category=category, doc_code=doc_code, limit=limit)
    return [s.KBSearchHit(citation=c.citation, doc_code=c.citation.split(" ")[0], section_number=c.section_number,
                          heading=c.heading, content=c.content, score=score) for c, score in hits]


# ---------------------------------------------------------------- System
@router.get("/system/stats", tags=["System"])
async def stats(session: AsyncSession = Depends(get_session)) -> dict[str, int]:
    out = {}
    for name, table in sorted(Base.metadata.tables.items()):
        out[name] = (await session.execute(select(func.count()).select_from(table))).scalar_one()
    return out


@router.get("/system/config", tags=["System"])
async def config() -> dict[str, object]:
    st = get_settings()
    providers = [p for p, k in (("openai", st.openai_api_key), ("anthropic", st.anthropic_api_key), ("gemini", st.gemini_api_key)) if k]
    llm = get_llm()
    return {
        "environment": st.environment,
        "database_dialect": st.database_url.split(":")[0],
        "llm_mode": "MOCK" if llm.provider == "mock" else "LIVE",
        "llm_provider": llm.provider,
        "llm_model": llm.model,
        "llm_providers_configured": providers,
        "hitl_confidence_threshold": st.hitl_confidence_threshold,
    }
