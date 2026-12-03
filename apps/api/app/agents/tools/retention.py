"""Retention tools (Phase 4): renewal churn analysis (Agent 2) and household cross-sell (Agent 4).

Read tools derive everything from the policy admin, billing, claims and CRM data through the deterministic
rules in `app.core.retention` / `app.core.cross_sell`. Side-effect tools are idempotent per key.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import models as m
from app.agents.runtime.tools import ToolContext, tool
from app.agents.tools.servicing import _least_loaded, tenure_years
from app.agents.tools.shared import ToolInput
from app.core import cross_sell, retention
from app.core.catalog import get_product
from app.knowledge.citations import cite
from app.models.base import new_id, utcnow
from app.schemas import core as s
from app.schemas.agents import PremiumChangeImpact, ProductBundle, ProductRecommendation, ProtectionGap, RetentionOffer
from app.schemas.enums import (
    Channel,
    ClaimStatus,
    Direction,
    InteractionType,
    LifeEventType,
    LineOfBusiness,
    NotificationStatus,
    PaymentPlan,
    PolicyStatus,
    Priority,
    RenewalOutcomeType,
    StaffRole,
)

L = LineOfBusiness
AT_FAULT_CAUSES = ("COLLISION", "LIABILITY_BI", "LIABILITY_PD")
INDICATED_TREND = 0.04  # book trend used when no renewal premium has been filed yet


async def _get(ctx: ToolContext, model, item_id: str, label: str):
    obj = await ctx.session.get(model, item_id)
    if obj is None:
        raise LookupError(f"{label} {item_id} not found")
    return obj


# =============================================================== Agent 2: renewal
class PolicyIdIn(ToolInput):
    policy_id: str


class RenewalContext(BaseModel):
    policy: s.PolicyRead
    customer_id: str
    customer_name: str
    customer_state: str
    preferred_channel: str
    email: str
    days_to_expiry: int
    window: str
    current_premium: float
    renewal_premium: float
    renewal_premium_estimated: bool
    rate_change_pct: float
    tenure_years: float
    active_lines: list[str]
    autopay: bool
    payment_plan: str
    engagement_score: float
    homeowner: bool
    claims_in_term: list[dict[str, Any]]
    complaints_180d: list[dict[str, Any]]
    worst_sentiment_180d: float | None
    past_due_amount: float
    nsf_count_12m: int
    prior_renewals: list[dict[str, Any]]
    band_retention_rate: float | None
    band_sample_size: int
    existing_discounts: list[str]
    collision_deductible: float | None
    physical_damage_premium: float
    already_reviewed_this_term: bool


async def renewal_context(ctx: ToolContext, policy_id: str) -> RenewalContext:
    pol = await _get(ctx, m.Policy, policy_id, "policy")
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    today = date.today()
    lines = list((await ctx.session.execute(select(m.Policy.line_of_business).where(
        m.Policy.customer_id == cust.id, m.Policy.status == PolicyStatus.ACTIVE))).scalars())
    claims = (await ctx.session.execute(select(m.Claim).where(
        m.Claim.policy_id == pol.id, m.Claim.loss_date >= pol.effective_date))).scalars().all()
    since = utcnow() - timedelta(days=180)
    inter = (await ctx.session.execute(select(m.CRMInteraction).where(
        m.CRMInteraction.customer_id == cust.id, m.CRMInteraction.occurred_at >= since))).scalars().all()
    complaints = [{"subject": i.subject, "occurred_at": i.occurred_at.date().isoformat(), "sentiment": i.sentiment}
                  for i in inter if i.interaction_type == InteractionType.COMPLAINT
                  or str(i.intent or "") == "COMPLAINT_ESCALATION"]
    sentiments = [i.sentiment for i in inter if i.sentiment is not None and i.direction == Direction.INBOUND]
    acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    history = (await ctx.session.execute(select(m.RenewalOutcome).where(m.RenewalOutcome.policy_id == pol.id)
                                         .order_by(m.RenewalOutcome.term_end_date.desc()))).scalars().all()
    estimated = pol.renewal_premium is None
    renewal_premium = pol.renewal_premium if not estimated else round(pol.total_premium * (1 + INDICATED_TREND), 2)
    change = (renewal_premium - pol.total_premium) / pol.total_premium if pol.total_premium else 0.0
    band = retention.rate_band(change)
    lo, hi = {"UNDER_5": (-100.0, 5.0), "5_TO_15": (5.0, 15.0), "OVER_15": (15.0, 1000.0)}[band]
    rows = (await ctx.session.execute(
        select(m.RenewalOutcome.outcome, func.count()).join(m.Policy, m.Policy.id == m.RenewalOutcome.policy_id)
        .where(m.Policy.line_of_business == pol.line_of_business, m.RenewalOutcome.rate_change_pct >= lo,
               m.RenewalOutcome.rate_change_pct < hi, m.RenewalOutcome.outcome != RenewalOutcomeType.NON_RENEWED_BY_CARRIER)
        .group_by(m.RenewalOutcome.outcome))).all()
    n = sum(c for _, c in rows)
    kept = sum(c for o, c in rows if o == RenewalOutcomeType.RENEWED)
    covs = {c.get("code"): c for c in pol.coverages or []}
    phys = sum(float(covs[k].get("premium") or 0) for k in ("COLL", "COMP") if k in covs)
    marker = f"renewal-review:{pol.id}:{pol.expiration_date.isoformat()}"
    reviewed = (await ctx.session.execute(select(m.CRMInteraction.id).where(
        m.CRMInteraction.meta["idempotency_key"].as_string().like(f"{marker}%")))).first() is not None
    days = (pol.expiration_date - today).days
    return RenewalContext(
        policy=s.PolicyRead.model_validate(pol), customer_id=cust.id, customer_name=cust.display_name,
        customer_state=cust.state, preferred_channel=str(cust.preferred_channel), email=cust.email,
        days_to_expiry=days, window=retention.sweep_window(days), current_premium=pol.total_premium,
        renewal_premium=renewal_premium, renewal_premium_estimated=estimated, rate_change_pct=round(change * 100, 2),
        tenure_years=tenure_years(cust.customer_since), active_lines=sorted({str(x) for x in lines}),
        autopay=bool(acct and acct.autopay_enabled), payment_plan=str(pol.payment_plan),
        engagement_score=cust.engagement_score, homeowner=cust.homeowner,
        claims_in_term=[{"claim_number": c.claim_number, "loss_date": c.loss_date.isoformat(), "cause": str(c.loss_cause),
                         "amount": c.estimated_loss_amount, "status": str(c.status)} for c in claims
                        if c.status != ClaimStatus.CLOSED_DENIED],
        complaints_180d=complaints, worst_sentiment_180d=min(sentiments) if sentiments else None,
        past_due_amount=acct.past_due_amount if acct else 0.0, nsf_count_12m=acct.nsf_count_12m if acct else 0,
        prior_renewals=[{"term_end_date": h.term_end_date.isoformat(), "rate_change_pct": h.rate_change_pct,
                         "outcome": str(h.outcome)} for h in history],
        band_retention_rate=round(kept / n, 3) if n else None, band_sample_size=n,
        existing_discounts=[d.get("code", "") for d in pol.discounts or []],
        collision_deductible=covs.get("COLL", {}).get("deductible"), physical_damage_premium=round(phys, 2),
        already_reviewed_this_term=reviewed)


def facts_from(c: RenewalContext) -> retention.RenewalFacts:
    return retention.RenewalFacts(
        line_of_business=L(c.policy.line_of_business), current_premium=c.current_premium, renewal_premium=c.renewal_premium,
        days_to_expiry=c.days_to_expiry, tenure_years=c.tenure_years, active_lines=c.active_lines,
        payment_plan=PaymentPlan(c.payment_plan), autopay=c.autopay, telematics_enrolled=c.policy.telematics_enrolled,
        engagement_score=c.engagement_score, homeowner=c.homeowner, claims_in_term=len(c.claims_in_term),
        at_fault_claims_in_term=sum(1 for x in c.claims_in_term if x["cause"] in AT_FAULT_CAUSES),
        complaints_180d=len(c.complaints_180d), worst_sentiment_180d=c.worst_sentiment_180d,
        past_due_amount=c.past_due_amount, nsf_count_12m=c.nsf_count_12m,
        prior_renewal_increases=sum(1 for h in c.prior_renewals if h["rate_change_pct"] > 10 and h["outcome"] == "RENEWED"),
        existing_discounts=c.existing_discounts, collision_deductible=c.collision_deductible,
        physical_damage_premium=c.physical_damage_premium, renewal_premium_estimated=c.renewal_premium_estimated)


@tool("get_renewal_context", "Everything the renewal review needs for one policy: premiums and rate change, tenure, "
      "bundle, billing behaviour, claims this term, complaints/sentiment (180 days), prior renewals and the book's "
      "historical retention for the same rate-change band.",
      input_model=PolicyIdIn, output_model=RenewalContext, tags=("policy_admin", "crm", "retention"))
async def get_renewal_context(ctx: ToolContext, a: PolicyIdIn) -> RenewalContext:
    return await renewal_context(ctx, a.policy_id)


class ChurnOut(BaseModel):
    churn_risk_score: float
    risk_tier: Literal["LOW", "MEDIUM", "HIGH"]
    retention_probability: float
    rate_band: str
    contributions: list[dict[str, Any]]
    citation: str


@tool("calculate_churn_propensity", "Explainable churn score 0-100 (every point attributed to a named driver per "
      "PC-CAT §5.3) blended with the book's historical retention for the rate band.",
      input_model=PolicyIdIn, output_model=ChurnOut, tags=("analytics", "retention"))
async def calculate_churn_propensity(ctx: ToolContext, a: PolicyIdIn) -> ChurnOut:
    c = await renewal_context(ctx, a.policy_id)
    r = retention.churn_score(facts_from(c))
    return ChurnOut(churn_risk_score=r.score, risk_tier=r.tier, rate_band=r.band,
                    retention_probability=retention.retention_probability(r.score, c.band_retention_rate),
                    contributions=[{"driver": d, "points": p} for d, p in r.contributions if p],
                    citation=cite("PC-CAT §5.3"))


@tool("analyze_rate_change_impact", "Premium change at renewal: amount, percent, price-shock band (PC-CAT §5.3) and "
      "the drivers behind it, in plain language.", input_model=PolicyIdIn, output_model=PremiumChangeImpact,
      tags=("pricing", "retention"))
async def analyze_rate_change_impact(ctx: ToolContext, a: PolicyIdIn) -> PremiumChangeImpact:
    c = await renewal_context(ctx, a.policy_id)
    f = facts_from(c)
    chg = f.rate_change
    band = retention.price_shock_band(chg)
    drivers = retention.premium_drivers(f, c.policy.state)
    for cl in c.claims_in_term:
        drivers.append(f"{cl['cause'].replace('_', ' ').lower()} claim {cl['claim_number']} on {cl['loss_date']} "
                       f"(${cl['amount']:,.0f})")
    word = {"NONE": "a small", "MODERATE": "a moderate", "HIGH": "a high", "SEVERE": "a severe"}[band]
    summary = (f"Renewal premium ${f.renewal_premium:,.2f} vs ${f.current_premium:,.2f} today "
               f"({chg:+.1%}, {'+' if chg >= 0 else '-'}${abs(f.renewal_premium - f.current_premium):,.2f}) - {word} "
               f"price change{' that historically drives shopping' if band in ('HIGH', 'SEVERE') else ''}.")
    return PremiumChangeImpact(current_premium=f.current_premium, renewal_premium=f.renewal_premium,
                               change_amount=round(f.renewal_premium - f.current_premium, 2), change_pct=round(chg * 100, 2),
                               price_shock_band=band, drivers=drivers, summary=summary)


class OffersIn(ToolInput):
    policy_id: str
    risk_tier: Literal["LOW", "MEDIUM", "HIGH"]


class OffersOut(BaseModel):
    offers: list[RetentionOffer]
    total_potential_savings: float
    supervisor_approval_required: bool


@tool("generate_retention_offers", "Retention offers the account qualifies for (PC-CAT §5.1): bundle, loyalty, "
      "telematics, deductible, autopay and - for HIGH risk - a discretionary credit, flagged when above the 10% "
      "standard authority (PC-CAT §5.2).", input_model=OffersIn, output_model=OffersOut, tags=("pricing", "retention"))
async def generate_retention_offers(ctx: ToolContext, a: OffersIn) -> OffersOut:
    c = await renewal_context(ctx, a.policy_id)
    offers = [RetentionOffer(offer_code=o.offer_code, description=o.description, premium_impact=o.premium_impact,
                             discount_pct=o.discount_pct, requires_supervisor_approval=o.requires_supervisor_approval,
                             citation=cite(o.citation))
              for o in retention.retention_offers(facts_from(c), a.risk_tier)]
    return OffersOut(offers=offers, total_potential_savings=round(-sum(o.premium_impact for o in offers), 2),
                     supervisor_approval_required=any(o.requires_supervisor_approval for o in offers))


class SpecialistIn(ToolInput):
    state: str
    role: StaffRole = StaffRole.RETENTION_SPECIALIST


class SpecialistOut(BaseModel):
    staff_id: str | None
    name: str | None
    email: str | None
    workload: str | None


@tool("find_retention_specialist", "Least-loaded active retention specialist licensed in the state (PC-CAT §5.4 T-90 "
      "assignment).", input_model=SpecialistIn, output_model=SpecialistOut, tags=("crm", "retention"))
async def find_retention_specialist(ctx: ToolContext, a: SpecialistIn) -> SpecialistOut:
    who = await _least_loaded(ctx, a.role, a.state)
    if who is None:
        return SpecialistOut(staff_id=None, name=None, email=None, workload=None)
    return SpecialistOut(staff_id=who.id, name=who.full_name, email=who.email,
                         workload=f"{who.current_workload}/{who.capacity}")


class RenewalNoticeIn(ToolInput):
    policy_id: str
    mode: Literal["SCHEDULE", "SEND"]
    window: str = Field(max_length=10)
    offers: list[RetentionOffer] = Field(default_factory=list)


class RenewalNoticeOut(BaseModel):
    status: Literal["SCHEDULED", "SENT"]
    idempotency_key: str
    scheduled_for: date | None
    duplicate: bool


@tool("schedule_renewal_notice", "Schedule (QUEUED for T-30) or send the automated renewal notice with any offers. "
      "Idempotent per policy term.", input_model=RenewalNoticeIn, output_model=RenewalNoticeOut, side_effects=True,
      tags=("comms", "retention"))
async def schedule_renewal_notice(ctx: ToolContext, a: RenewalNoticeIn) -> RenewalNoticeOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    key = f"renewal-notice:{pol.id}:{pol.expiration_date.isoformat()}"
    when = pol.expiration_date - timedelta(days=30)
    existing = (await ctx.session.execute(select(m.Notification).where(m.Notification.idempotency_key == key))).scalar_one_or_none()
    if existing is not None:
        if a.mode == "SEND" and existing.status == NotificationStatus.QUEUED:
            existing.status, existing.sent_at = NotificationStatus.SENT, utcnow()
            await ctx.session.flush()
            return RenewalNoticeOut(status="SENT", idempotency_key=key, scheduled_for=None, duplicate=False)
        return RenewalNoticeOut(status="SENT" if existing.status == NotificationStatus.SENT else "SCHEDULED",
                                idempotency_key=key, scheduled_for=None if existing.sent_at else when, duplicate=True)
    product = get_product(pol.line_of_business).name
    premium = pol.renewal_premium or pol.total_premium
    body = (f"Hi {cust.first_name or cust.display_name}, your {product} policy {pol.policy_number} renews on "
            f"{pol.expiration_date:%b %d, %Y} at ${premium:,.2f}.")
    if a.offers:
        body += " Ways to save: " + "; ".join(f"{o.description} (save ${-o.premium_impact:,.0f})" for o in a.offers[:3]) + "."
    send = a.mode == "SEND"
    ctx.session.add(m.Notification(id=new_id(), idempotency_key=key, channel=Channel.EMAIL, template="RENEWAL_NOTICE",
                                   recipient=cust.email, subject=f"Your renewal - policy {pol.policy_number}", body=body,
                                   customer_id=cust.id, policy_id=pol.id,
                                   status=NotificationStatus.SENT if send else NotificationStatus.QUEUED,
                                   sent_at=utcnow() if send else None))
    await ctx.session.flush()
    return RenewalNoticeOut(status="SENT" if send else "SCHEDULED", idempotency_key=key,
                            scheduled_for=None if send else when, duplicate=False)


class ApplyOfferIn(ToolInput):
    policy_id: str
    offer_code: Literal["LOYALTY_CREDIT", "DISCRETIONARY_CREDIT"]
    discount_pct: float = Field(gt=0, le=0.30)
    reason: str = Field(max_length=300)


class ApplyOfferOut(BaseModel):
    policy_number: str
    renewal_premium_before: float
    renewal_premium_after: float
    credit_amount: float
    duplicate: bool


@tool("apply_retention_offer", "Apply an approved renewal credit to the proposed renewal premium (recorded on the "
      "policy's discounts with term=RENEWAL). Idempotent per policy term and offer.",
      input_model=ApplyOfferIn, output_model=ApplyOfferOut, side_effects=True, tags=("pricing", "retention"))
async def apply_retention_offer(ctx: ToolContext, a: ApplyOfferIn) -> ApplyOfferOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    term = pol.expiration_date.isoformat()
    prior = next((d for d in pol.discounts or [] if d.get("code") == a.offer_code and d.get("term") == "RENEWAL"
                  and d.get("renewal_effective") == term), None)
    base = pol.renewal_premium if pol.renewal_premium is not None else round(pol.total_premium * (1 + INDICATED_TREND), 2)
    if prior is not None:
        return ApplyOfferOut(policy_number=pol.policy_number, renewal_premium_before=prior["premium_before"],
                             renewal_premium_after=base, credit_amount=prior["amount"], duplicate=True)
    amount = round(base * a.discount_pct, 2)
    pol.discounts = list(pol.discounts or []) + [{"code": a.offer_code, "pct": a.discount_pct, "amount": amount,
                                                  "term": "RENEWAL", "renewal_effective": term, "premium_before": base,
                                                  "reason": a.reason, "applied_by": ctx.agent_id}]
    pol.renewal_premium = round(base - amount, 2)
    await ctx.session.flush()
    return ApplyOfferOut(policy_number=pol.policy_number, renewal_premium_before=base, renewal_premium_after=pol.renewal_premium,
                         credit_amount=amount, duplicate=False)


# =============================================================== Agent 4: cross-sell
class HouseholdIn(ToolInput):
    customer_id: str
    life_events: list[LifeEventType] = Field(default_factory=list)


class InForceLineOut(BaseModel):
    line_of_business: LineOfBusiness
    policy_number: str
    total_premium: float
    key_limits: dict[str, Any]
    discounts: list[str]


class HouseholdOut(BaseModel):
    customer_id: str
    customer_number: str
    first_name: str | None
    state: str
    city: str
    homeowner: bool
    marital_status: str | None
    dependents: int
    annual_income: float | None
    age: int | None
    tenure_years: float
    engagement_score: float
    preferred_channel: str
    in_force: list[InForceLineOut]
    recent_life_events: dict[str, date]
    producer_id: str | None
    recent_interactions: list[str]


async def household(ctx: ToolContext, customer_id: str) -> tuple[cross_sell.Household, m.Customer, list[m.Policy], list[str]]:
    cust = await _get(ctx, m.Customer, customer_id, "customer")
    pols = list((await ctx.session.execute(select(m.Policy).where(
        m.Policy.customer_id == cust.id, m.Policy.status == PolicyStatus.ACTIVE))).scalars())
    texts = list((await ctx.session.execute(select(m.CRMInteraction.content).where(
        m.CRMInteraction.customer_id == cust.id, m.CRMInteraction.direction == Direction.INBOUND,
        m.CRMInteraction.occurred_at >= utcnow() - timedelta(days=90)).order_by(m.CRMInteraction.occurred_at.desc())
        .limit(5))).scalars())
    today = date.today()
    age = None
    if cust.date_of_birth:
        age = today.year - cust.date_of_birth.year - ((today.month, today.day) < (cust.date_of_birth.month, cust.date_of_birth.day))
    h = cross_sell.Household(
        customer_id=cust.id, state=cust.state, zip_code=cust.zip_code, city=cust.city, homeowner=cust.homeowner,
        marital_status=str(cust.marital_status) if cust.marital_status else None, dependents=cust.dependents,
        household_size=cust.household_size, annual_income=cust.annual_income, age=age, credit_tier=cust.credit_tier,
        tenure_years=tenure_years(cust.customer_since), engagement_score=cust.engagement_score,
        lines=[cross_sell.InForceLine(L(p.line_of_business), p.policy_number, p.total_premium, p.coverages or [],
                                      p.insured_risks or {}, [d.get("code", "") for d in p.discounts or []
                                                              if d.get("term") != "RENEWAL"]) for p in pols],
        life_events=list(cust.life_events or []), as_of=today, interaction_text=" ".join(t or "" for t in texts))
    return h, cust, pols, texts


@tool("get_household_profile", "Household profile for cross-sell: demographics, in-force lines with key limits, recent "
      "life events (12 months) and the latest inbound conversations.",
      input_model=HouseholdIn, output_model=HouseholdOut, tags=("crm", "cross_sell"))
async def get_household_profile(ctx: ToolContext, a: HouseholdIn) -> HouseholdOut:
    h, cust, pols, texts = await household(ctx, a.customer_id)
    key = {"BI", "PD", "COV_A", "COV_C", "COV_E", "UMB", "DB", "COLL"}
    return HouseholdOut(
        customer_id=cust.id, customer_number=cust.customer_number, first_name=cust.first_name, state=cust.state,
        city=cust.city, homeowner=cust.homeowner, marital_status=h.marital_status, dependents=cust.dependents,
        annual_income=cust.annual_income, age=h.age, tenure_years=h.tenure_years, engagement_score=cust.engagement_score,
        preferred_channel=str(cust.preferred_channel),
        in_force=[InForceLineOut(line_of_business=ln.line_of_business, policy_number=ln.policy_number,
                                 total_premium=ln.total_premium, discounts=ln.discounts,
                                 key_limits={c["code"]: c.get("limit") for c in ln.coverages if c.get("code") in key})
                  for ln in h.lines],
        recent_life_events={k.value: v for k, v in h.recent_events().items()},
        producer_id=next((p.producer_id for p in pols if p.producer_id), None), recent_interactions=texts)


class GapsOut(BaseModel):
    gaps: list[ProtectionGap]
    gap_codes: list[str]
    citations: list[str]


@tool("analyze_household_protection_gaps", "Protection gaps from life events and in-force coverage (PC-CAT §4.1-§4.3): "
      "uninsured dwelling, no life cover with dependents, liability exposure, gap coverage, valuables, business.",
      input_model=HouseholdIn, output_model=GapsOut, tags=("analytics", "cross_sell"))
async def analyze_household_protection_gaps(ctx: ToolContext, a: HouseholdIn) -> GapsOut:
    h, *_ = await household(ctx, a.customer_id)
    gaps = cross_sell.detect_gaps(h, a.life_events)
    return GapsOut(gaps=[ProtectionGap(gap=g.gap, current_state=g.current_state, risk_explanation=g.risk_explanation,
                                       severity=g.severity) for g in gaps],
                   gap_codes=[g.code for g in gaps], citations=[cite(c) for c in dict.fromkeys(g.citation for g in gaps)])


class MatchOut(BaseModel):
    recommendations: list[ProductRecommendation]
    assumptions: dict[str, dict[str, Any]]
    bundles: list[ProductBundle]
    conversion_propensity: float
    outreach_priority: Priority
    outreach_priority_rank: int
    gap_codes: list[str]


@tool("match_cross_sell_products", "Products that close each gap, priced on the rating engine with an indicative "
      "profile (assumptions returned), multi-policy bundle savings, bundles, conversion propensity and the "
      "customer's rank in the open cross-sell queue.", input_model=HouseholdIn, output_model=MatchOut,
      tags=("pricing", "cross_sell"))
async def match_cross_sell_products(ctx: ToolContext, a: HouseholdIn) -> MatchOut:
    h, cust, *_ = await household(ctx, a.customer_id)
    gaps = cross_sell.detect_gaps(h, a.life_events)
    recs = cross_sell.recommend(h, gaps)
    prop = cross_sell.propensity(h, gaps)
    # rank against other open cross-sell opportunities logged in the last 14 days
    rows = (await ctx.session.execute(select(m.CRMInteraction.meta).where(
        m.CRMInteraction.interaction_type == InteractionType.CAMPAIGN, m.CRMInteraction.customer_id != cust.id,
        m.CRMInteraction.occurred_at >= utcnow() - timedelta(days=14)))).scalars().all()
    ahead = sum(1 for meta in rows if (meta or {}).get("cross_sell_propensity", 0) > prop)
    return MatchOut(
        recommendations=[ProductRecommendation(line_of_business=r.line_of_business, product_code=r.product_code,
                                               rationale=r.rationale, estimated_annual_premium=r.estimated_annual_premium,
                                               bundle_savings=r.bundle_savings, citation=cite(r.citation)) for r in recs],
        assumptions={f"{r.line_of_business.value}{'_UPSELL' if r.upsell else ''}": r.assumptions for r in recs},
        bundles=[ProductBundle.model_validate(b) for b in cross_sell.bundles(h, recs)], conversion_propensity=prop,
        outreach_priority=cross_sell.priority(h, gaps), outreach_priority_rank=ahead + 1, gap_codes=[g.code for g in gaps])


class CampaignIn(ToolInput):
    customer_id: str
    campaign_key: str = Field(min_length=8, max_length=120)
    trigger_event: str = Field(max_length=40)
    priority: Priority
    propensity: float = Field(ge=0, le=1)
    products: list[str] = Field(min_length=1)
    headline: str = Field(max_length=200)
    pitch_script: str
    customer_message: str


class CampaignOut(BaseModel):
    campaign_id: str
    producer_id: str | None
    producer_name: str | None
    customer_channel: str
    customer_notification_status: str
    producer_notified: bool
    follow_up_due: date
    duplicate: bool


FOLLOW_UP_DAYS = {Priority.URGENT: 1, Priority.HIGH: 2, Priority.NORMAL: 5, Priority.LOW: 10}


@tool("launch_cross_sell_campaign", "Trigger the personalised campaign: assign the household's producer (or the best "
      "licensed rep), notify them with the pitch, message the customer on their preferred channel and log the "
      "opportunity on the CRM timeline. Idempotent per campaign_key.",
      input_model=CampaignIn, output_model=CampaignOut, side_effects=True, tags=("comms", "crm", "cross_sell"))
async def launch_cross_sell_campaign(ctx: ToolContext, a: CampaignIn) -> CampaignOut:
    cust = await _get(ctx, m.Customer, a.customer_id, "customer")
    key_expr = m.CRMInteraction.meta["idempotency_key"].as_string()
    prior = (await ctx.session.execute(select(m.CRMInteraction).where(key_expr == a.campaign_key))).scalars().first()
    due = date.today() + timedelta(days=FOLLOW_UP_DAYS[a.priority])
    if prior is not None:
        meta = prior.meta or {}
        return CampaignOut(campaign_id=prior.id, producer_id=meta.get("producer_id"), producer_name=meta.get("producer_name"),
                           customer_channel=meta.get("customer_channel", "EMAIL"),
                           customer_notification_status=meta.get("customer_notification_status", "SENT"),
                           producer_notified=bool(meta.get("producer_id")),
                           follow_up_due=date.fromisoformat(meta.get("follow_up_due", due.isoformat())), duplicate=True)
    producer_id = (await ctx.session.execute(select(m.Policy.producer_id).where(
        m.Policy.customer_id == cust.id, m.Policy.producer_id.is_not(None)))).scalars().first()
    rep = await ctx.session.get(m.StaffMember, producer_id) if producer_id else None
    if rep is None or not rep.active or rep.role != StaffRole.SALES_REP:
        rep = await _least_loaded(ctx, StaffRole.SALES_REP, cust.state)
    now = utcnow()
    if rep is not None:
        ctx.session.add(m.Notification(
            id=new_id(), idempotency_key=f"xsell-rep:{a.campaign_key}"[:160], channel=Channel.EMAIL, template="CROSS_SELL_LEAD",
            recipient=rep.email, subject=f"[{a.priority.value}] {a.headline}"[:200], customer_id=cust.id,
            body=f"{a.headline}\nProducts: {', '.join(a.products)}\nConversion propensity {a.propensity:.0%}. "
                 f"Follow up by {due:%b %d}.\n\n{a.pitch_script}", status=NotificationStatus.SENT, sent_at=now))
    ch = cust.preferred_channel if cust.preferred_channel in (Channel.EMAIL, Channel.SMS) else Channel.EMAIL
    ctx.session.add(m.Notification(
        id=new_id(), idempotency_key=f"xsell-cust:{a.campaign_key}"[:160], channel=ch, template="CROSS_SELL_OFFER",
        recipient=cust.email if ch is Channel.EMAIL else cust.phone, customer_id=cust.id,
        subject="A few things to review after your big news" if ch is Channel.EMAIL else None,
        body=a.customer_message, status=NotificationStatus.SENT, sent_at=now))
    row = m.CRMInteraction(
        id=new_id(), customer_id=cust.id, channel=ch, direction=Direction.OUTBOUND, interaction_type=InteractionType.CAMPAIGN,
        subject=a.headline[:200], content=f"Cross-sell campaign ({a.trigger_event}): {', '.join(a.products)}",
        occurred_at=now, handled_by=ctx.agent_id,
        meta={"idempotency_key": a.campaign_key, "trace_id": ctx.trace_id, "run_id": ctx.run_id,
              "cross_sell_propensity": a.propensity, "priority": a.priority.value, "products": a.products,
              "producer_id": rep.id if rep else None, "producer_name": rep.full_name if rep else None,
              "customer_channel": ch.value, "customer_notification_status": "SENT", "follow_up_due": due.isoformat()})
    ctx.session.add(row)
    if rep is not None:
        rep.current_workload += 1
    await ctx.session.flush()
    return CampaignOut(campaign_id=row.id, producer_id=rep.id if rep else None, producer_name=rep.full_name if rep else None,
                       customer_channel=ch.value, customer_notification_status="SENT", producer_notified=rep is not None,
                       follow_up_due=due, duplicate=False)
