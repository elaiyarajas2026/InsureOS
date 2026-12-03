"""Cross-agent tools over the Core Insurance Mock Engine (read tools + idempotent communication tools).

Line-of-business tools (bind policy, register claim, ...) are added with their agents in Phases 3-5.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from app import models as m
from app.agents.runtime.tools import ToolContext, tool
from app.core import pricing
from app.core.normalize import normalize
from app.knowledge.retriever import RetrievalHit, retrieve
from app.models.base import new_id, utcnow
from app.schemas import core as s
from app.schemas.enums import (
    Channel,
    ClaimStatus,
    CustomerIntent,
    Direction,
    InteractionType,
    KBCategory,
    LineOfBusiness,
    NotificationStatus,
    PolicyStatus,
    RiskTier,
    WatchlistEntityType,
)


class ToolInput(BaseModel):
    model_config = {"extra": "forbid"}


# ---------------------------------------------------------------- knowledge base
class RetrieveIn(ToolInput):
    query: str = Field(min_length=3)
    k: int = Field(5, ge=1, le=20)
    category: KBCategory | None = None
    line_of_business: LineOfBusiness | None = None
    doc_codes: list[str] | None = None


class RetrieveOut(BaseModel):
    hits: list[RetrievalHit]


@tool("retrieve_guidelines", "Hybrid (BM25 + vector) search of underwriting guidelines, policy wordings, servicing "
      "and claims rules. Returns citable sections such as 'UW-HO §5.2 Occupancy and Vacancy'.",
      input_model=RetrieveIn, output_model=RetrieveOut, tags=("knowledge",))
async def retrieve_guidelines(ctx: ToolContext, a: RetrieveIn) -> RetrieveOut:
    hits = await retrieve(ctx.session, a.query, k=a.k, category=a.category, line_of_business=a.line_of_business,
                          doc_codes=a.doc_codes)
    return RetrieveOut(hits=hits)


# ---------------------------------------------------------------- CRM / policy admin reads
class CustomerIn(ToolInput):
    customer_id: str


class CustomerProfileOut(BaseModel):
    customer: s.CustomerRead
    active_policy_count: int
    lines_of_business: list[str]
    open_claim_count: int
    tenure_years: float


@tool("get_customer_profile", "Customer master record plus a summary of active policies and open claims.",
      input_model=CustomerIn, output_model=CustomerProfileOut, tags=("crm",))
async def get_customer_profile(ctx: ToolContext, a: CustomerIn) -> CustomerProfileOut:
    cust = await ctx.session.get(m.Customer, a.customer_id)
    if cust is None:
        raise LookupError(f"customer {a.customer_id} not found")
    lobs = (await ctx.session.execute(select(m.Policy.line_of_business).where(
        m.Policy.customer_id == cust.id, m.Policy.status == PolicyStatus.ACTIVE))).scalars().all()
    open_claims = (await ctx.session.execute(select(func.count()).select_from(m.Claim).where(
        m.Claim.customer_id == cust.id,
        m.Claim.status.notin_([ClaimStatus.SETTLED, ClaimStatus.CLOSED_DENIED, ClaimStatus.CLOSED_NO_PAY])))).scalar_one()
    tenure = (utcnow().date() - cust.customer_since).days / 365.25
    return CustomerProfileOut(customer=s.CustomerRead.model_validate(cust), active_policy_count=len(lobs),
                              lines_of_business=sorted({str(x) for x in lobs}), open_claim_count=open_claims,
                              tenure_years=round(max(tenure, 0), 2))


class PolicyIn(ToolInput):
    policy_id: str | None = None
    policy_number: str | None = None

    @model_validator(mode="after")
    def _one(self):
        if not (self.policy_id or self.policy_number):
            raise ValueError("policy_id or policy_number is required")
        return self


@tool("get_policy", "Policy record (coverages, insured risks, endorsements, premium) by id or policy number.",
      input_model=PolicyIn, output_model=s.PolicyRead, tags=("policy_admin",))
async def get_policy(ctx: ToolContext, a: PolicyIn) -> s.PolicyRead:
    stmt = select(m.Policy).where(m.Policy.id == a.policy_id) if a.policy_id else \
        select(m.Policy).where(m.Policy.policy_number == a.policy_number)
    pol = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if pol is None:
        raise LookupError(f"policy {a.policy_id or a.policy_number} not found")
    return s.PolicyRead.model_validate(pol)


# ---------------------------------------------------------------- SIU
class ScreenIn(ToolInput):
    entity_type: WatchlistEntityType
    value: str = Field(min_length=2)


class ScreenOut(BaseModel):
    normalized: str
    matches: list[s.WatchlistRead]


@tool("screen_watchlist", "Screen a person, phone, email, address, provider or VIN against the active SIU watchlist.",
      input_model=ScreenIn, output_model=ScreenOut, tags=("siu",))
async def screen_watchlist(ctx: ToolContext, a: ScreenIn) -> ScreenOut:
    norm = normalize(a.entity_type, a.value)
    rows = (await ctx.session.execute(select(m.SIUWatchlistEntry).where(
        m.SIUWatchlistEntry.entity_type == a.entity_type, m.SIUWatchlistEntry.normalized_value == norm,
        m.SIUWatchlistEntry.active.is_(True)))).scalars().all()
    return ScreenOut(normalized=norm, matches=[s.WatchlistRead.model_validate(r) for r in rows])


# ---------------------------------------------------------------- pricing & market
@tool("rate_premium", "Deterministic rating engine: premium breakdown for one package (factors, discounts, fees).",
      input_model=pricing.PricingRequest, output_model=pricing.PremiumBreakdown, tags=("pricing",))
async def rate_premium(ctx: ToolContext, a: pricing.PricingRequest) -> pricing.PremiumBreakdown:
    return pricing.rate(a)


class BenchmarkIn(ToolInput):
    line_of_business: LineOfBusiness
    state: str = Field(min_length=2, max_length=2)
    risk_tier: RiskTier | None = None


class BenchmarkOut(BaseModel):
    benchmarks: list[s.CompetitorBenchmarkRead]


@tool("get_competitor_benchmarks", "Competitor average/low/high annual premiums for a line, state and risk tier.",
      input_model=BenchmarkIn, output_model=BenchmarkOut, tags=("market",))
async def get_competitor_benchmarks(ctx: ToolContext, a: BenchmarkIn) -> BenchmarkOut:
    stmt = select(m.CompetitorBenchmark).where(m.CompetitorBenchmark.line_of_business == a.line_of_business,
                                               m.CompetitorBenchmark.state == a.state.upper())
    if a.risk_tier:
        stmt = stmt.where(m.CompetitorBenchmark.risk_tier == a.risk_tier)
    rows = (await ctx.session.execute(stmt.order_by(m.CompetitorBenchmark.carrier_name))).scalars().all()
    return BenchmarkOut(benchmarks=[s.CompetitorBenchmarkRead.model_validate(r) for r in rows])


# ---------------------------------------------------------------- communications (side effects, idempotent)
class NotifyIn(ToolInput):
    idempotency_key: str = Field(min_length=8, max_length=160)
    channel: Channel
    template: str = Field(max_length=60)
    recipient: str = Field(max_length=160)
    body: str = Field(min_length=1)
    subject: str | None = Field(None, max_length=200)
    customer_id: str | None = None
    policy_id: str | None = None
    claim_id: str | None = None


class NotifyOut(BaseModel):
    notification: s.NotificationRead
    duplicate: bool


@tool("send_notification", "Send an outbound email/SMS/letter. Idempotent: the same idempotency_key never sends twice.",
      input_model=NotifyIn, output_model=NotifyOut, side_effects=True, tags=("comms",))
async def send_notification(ctx: ToolContext, a: NotifyIn) -> NotifyOut:
    existing = (await ctx.session.execute(select(m.Notification).where(
        m.Notification.idempotency_key == a.idempotency_key))).scalar_one_or_none()
    if existing is not None:
        return NotifyOut(notification=s.NotificationRead.model_validate(existing), duplicate=True)
    now = utcnow()
    row = m.Notification(id=new_id(), status=NotificationStatus.SENT, sent_at=now, **a.model_dump())
    ctx.session.add(row)
    await ctx.session.flush()
    return NotifyOut(notification=s.NotificationRead.model_validate(row), duplicate=False)


class InteractionIn(ToolInput):
    idempotency_key: str = Field(min_length=8, max_length=160)
    channel: Channel
    direction: Direction
    interaction_type: InteractionType
    subject: str = Field(max_length=200)
    content: str
    customer_id: str | None = None
    lead_id: str | None = None
    policy_id: str | None = None
    claim_id: str | None = None
    intent: CustomerIntent | None = None
    sentiment: float | None = Field(None, ge=-1, le=1)


class InteractionOut(BaseModel):
    interaction: s.InteractionRead
    duplicate: bool


@tool("log_crm_interaction", "Record an interaction on the CRM timeline. Idempotent per idempotency_key.",
      input_model=InteractionIn, output_model=InteractionOut, side_effects=True, safe_before_approval=True,
      tags=("crm",))
async def log_crm_interaction(ctx: ToolContext, a: InteractionIn) -> InteractionOut:
    key_expr = m.CRMInteraction.meta["idempotency_key"].as_string()
    existing = (await ctx.session.execute(select(m.CRMInteraction).where(key_expr == a.idempotency_key))).scalars().first()
    if existing is not None:
        return InteractionOut(interaction=s.InteractionRead.model_validate(existing), duplicate=True)
    data = a.model_dump(exclude={"idempotency_key"})
    row = m.CRMInteraction(id=new_id(), occurred_at=utcnow(), handled_by=ctx.agent_id,
                           meta={"idempotency_key": a.idempotency_key, "trace_id": ctx.trace_id, "run_id": ctx.run_id},
                           **data)
    ctx.session.add(row)
    await ctx.session.flush()
    return InteractionOut(interaction=s.InteractionRead.model_validate(row), duplicate=False)
