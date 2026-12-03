"""Acquisition tools (Phase 3): lead qualification, underwriting, quoting and policy setup.

Read tools are pure lookups / deterministic engines. Side-effect tools are idempotent: each takes the id of
the record it creates (pre-allocated by the agent during analysis) or checks a natural key first, so a
retried run or a re-delivered event never creates duplicates.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import models as m
from app.agents.runtime.tools import ToolContext, tool
from app.agents.tools.shared import ToolInput
from app.core import leads as lead_rules
from app.core import quoting, underwriting
from app.core.billing import add_months, build_installment_schedule
from app.core.catalog import get_product
from app.core.numbering import next_number
from app.core.pricing import DiscountContext, PremiumBreakdown
from app.knowledge.citations import cite
from app.models.base import new_id, utcnow
from app.schemas import core as s
from app.schemas.agents import GeneratedDocument, SLAStatus, TermMismatch
from app.schemas.enums import (
    AppetiteFit,
    BillingStatus,
    Channel,
    ClaimStatus,
    Direction,
    InstallmentStatus,
    InteractionType,
    LeadStatus,
    LeadTier,
    LineOfBusiness,
    NotificationStatus,
    PackageTier,
    PaymentMethod,
    PaymentPlan,
    PolicyStatus,
    Priority,
    QuoteStatus,
    RiskTier,
    StaffRole,
    SubmissionStatus,
    TransactionType,
    UWDecisionType,
    WatchlistEntityType,
)

L = LineOfBusiness
APPROVED_DECISIONS = (UWDecisionType.APPROVE, UWDecisionType.APPROVE_WITH_CONDITIONS)
OPEN_SUBMISSION = (SubmissionStatus.RECEIVED, SubmissionStatus.IN_REVIEW, SubmissionStatus.REFERRED)


async def _get(ctx: ToolContext, model, item_id: str, label: str):
    obj = await ctx.session.get(model, item_id)
    if obj is None:
        raise LookupError(f"{label} {item_id} not found")
    return obj


async def customer_facts(ctx: ToolContext, customer: m.Customer) -> quoting.CustomerFacts:
    lines = (await ctx.session.execute(select(m.Policy.line_of_business).where(
        m.Policy.customer_id == customer.id, m.Policy.status == PolicyStatus.ACTIVE))).scalars().all()
    since = date.today() - timedelta(days=365 * 5)
    claims = (await ctx.session.execute(select(func.count()).select_from(m.Claim).where(
        m.Claim.customer_id == customer.id, m.Claim.loss_date >= since,
        m.Claim.status.notin_([ClaimStatus.CLOSED_DENIED])))).scalar_one()
    tenure = max(0.0, (date.today() - customer.customer_since).days / 365.25)
    return quoting.CustomerFacts(credit_tier=customer.credit_tier, zip_code=customer.zip_code, tenure_years=round(tenure, 2),
                                 active_lines=sorted({str(x) for x in lines}), claims_5y=claims)


class FactsModel(BaseModel):
    credit_tier: str
    zip_code: str | None
    tenure_years: float
    active_lines: list[str]
    claims_5y: int


def _facts_model(f: quoting.CustomerFacts) -> FactsModel:
    return FactsModel(credit_tier=str(f.credit_tier), zip_code=f.zip_code, tenure_years=f.tenure_years,
                      active_lines=f.active_lines, claims_5y=f.claims_5y)


# ====================================================================== Agent 10 - lead qualification
class LeadIn(ToolInput):
    lead_id: str


class LeadOut(BaseModel):
    lead: s.LeadRead
    existing_customer: bool
    customer_active_lines: list[str]


@tool("get_lead", "Lead record from the CRM plus whether the prospect is already a customer.",
      input_model=LeadIn, output_model=LeadOut, tags=("crm", "acquisition"))
async def get_lead(ctx: ToolContext, a: LeadIn) -> LeadOut:
    lead = await _get(ctx, m.Lead, a.lead_id, "lead")
    lines: list[str] = []
    existing = False
    if lead.customer_id:
        lines = sorted({str(x) for x in (await ctx.session.execute(select(m.Policy.line_of_business).where(
            m.Policy.customer_id == lead.customer_id, m.Policy.status == PolicyStatus.ACTIVE))).scalars()})
        existing = bool(lines)
    return LeadOut(lead=s.LeadRead.model_validate(lead), existing_customer=existing, customer_active_lines=lines)


def _snapshot(lead: s.LeadRead, existing: bool) -> lead_rules.LeadSnapshot:
    return lead_rules.LeadSnapshot(
        lead_number=lead.lead_number, state=lead.state, product_interest=lead.product_interest, source=lead.source,
        email=lead.email, phone=lead.phone, date_of_birth=lead.date_of_birth, digital_signals=dict(lead.digital_signals),
        current_carrier=lead.current_carrier, current_premium=lead.current_premium, notes=lead.notes,
        business_name=lead.business_name, existing_customer=existing, captured_at=lead.captured_at)


class EligibilityOut(BaseModel):
    status: Literal["ELIGIBLE", "INELIGIBLE"]
    checks: list[dict[str, Any]]
    failed_reasons: list[str]
    partner_referral: bool
    citations: list[str]


@tool("check_baseline_eligibility", "UW-GEN §2-§3 baseline screen: admitted state, line availability, contact "
      "validity, applicant age and excluded risks. Every check cites its rule.",
      input_model=LeadIn, output_model=EligibilityOut, tags=("acquisition", "rules"))
async def check_baseline_eligibility(ctx: ToolContext, a: LeadIn) -> EligibilityOut:
    info = await get_lead(ctx, a)
    el = lead_rules.check_eligibility(_snapshot(info.lead, info.existing_customer))
    checks = [c.as_dict() | {"citation": cite(c.citation_ref)} for c in el.checks]
    return EligibilityOut(status="ELIGIBLE" if el.eligible else "INELIGIBLE", checks=checks,
                          failed_reasons=[f"{c.detail} ({cite(c.citation_ref)})" for c in el.failed],
                          partner_referral=el.state_related,
                          citations=list(dict.fromkeys(cite(c.citation_ref) for c in el.checks)))


class ScoreOut(BaseModel):
    eligible: bool
    score: float
    probability: float
    tier: LeadTier
    components: dict[str, float]
    signals: list[str]
    missing_data: list[str]
    follow_up_sla_minutes: int | None


@tool("score_lead_conversion_propensity", "Qualification score (intent, fit, source quality, timing; UW-GEN §3.4-3.5), "
      "calibrated conversion probability and lead tier.",
      input_model=LeadIn, output_model=ScoreOut, tags=("acquisition", "model"))
async def score_lead_conversion_propensity(ctx: ToolContext, a: LeadIn) -> ScoreOut:
    info = await get_lead(ctx, a)
    snap = _snapshot(info.lead, info.existing_customer)
    el = lead_rules.check_eligibility(snap)
    sc = lead_rules.score_lead(snap, el, now=utcnow())
    return ScoreOut(eligible=el.eligible, score=sc.score, probability=sc.probability, tier=sc.tier,
                    components=sc.components, signals=sc.signals, missing_data=sc.missing_data,
                    follow_up_sla_minutes=sc.follow_up_sla_minutes)


class RepIn(ToolInput):
    state: str = Field(min_length=2, max_length=2)
    line_of_business: LineOfBusiness
    top_n: int = Field(3, ge=1, le=10)


class RepCandidate(BaseModel):
    staff_id: str
    name: str
    email: str
    score: float
    workload: int
    capacity: int
    reasons: list[str]


class RepOut(BaseModel):
    candidates: list[RepCandidate]
    citation: str


@tool("assign_optimal_sales_rep", "Rank active sales reps licensed in the state with spare capacity, preferring the "
      "requested line, then conversion performance (UW-GEN §3.6). Read-only: the assignment is an action.",
      input_model=RepIn, output_model=RepOut, tags=("acquisition", "routing"))
async def assign_optimal_sales_rep(ctx: ToolContext, a: RepIn) -> RepOut:
    reps = (await ctx.session.execute(select(m.StaffMember).where(
        m.StaffMember.role == StaffRole.SALES_REP, m.StaffMember.active.is_(True)))).scalars().all()
    out = []
    for r in reps:
        if a.state.upper() not in (r.licensed_states or []) or r.current_workload >= r.capacity:
            continue
        specialist = str(a.line_of_business) in (r.specialties or [])
        headroom = 1 - r.current_workload / max(r.capacity, 1)
        score = round((40 if specialist else 0) + 40 * r.performance_score + 20 * headroom, 2)
        reasons = [f"licensed in {a.state.upper()}", f"workload {r.current_workload}/{r.capacity}",
                   f"conversion score {r.performance_score:.2f}"] + ([f"specialises in {a.line_of_business}"] if specialist else [])
        out.append(RepCandidate(staff_id=r.id, name=r.full_name, email=r.email, score=score, workload=r.current_workload,
                                capacity=r.capacity, reasons=reasons))
    out.sort(key=lambda c: (-c.score, c.name))
    return RepOut(candidates=out[: a.top_n], citation=cite("UW-GEN §3.6"))


class LeadUpdateIn(ToolInput):
    lead_id: str
    qualification_score: float = Field(ge=0, le=100)
    conversion_probability: float = Field(ge=0, le=1)
    lead_tier: LeadTier
    status: LeadStatus
    assigned_rep_id: str | None = None


class LeadUpdateOut(BaseModel):
    lead: s.LeadRead
    changed: bool


@tool("update_lead_qualification", "Write the qualification result to the CRM lead and assign the rep (idempotent; "
      "rep workload is incremented only on a new assignment).",
      input_model=LeadUpdateIn, output_model=LeadUpdateOut, side_effects=True, tags=("crm", "acquisition"))
async def update_lead_qualification(ctx: ToolContext, a: LeadUpdateIn) -> LeadUpdateOut:
    lead = await _get(ctx, m.Lead, a.lead_id, "lead")
    new = {"qualification_score": a.qualification_score, "conversion_probability": a.conversion_probability,
           "lead_tier": a.lead_tier, "status": a.status, "assigned_rep_id": a.assigned_rep_id or lead.assigned_rep_id}
    changed = any(getattr(lead, k) != v for k, v in new.items())
    if a.assigned_rep_id and a.assigned_rep_id != lead.assigned_rep_id:
        rep = await _get(ctx, m.StaffMember, a.assigned_rep_id, "staff member")
        rep.current_workload += 1
    for k, v in new.items():
        setattr(lead, k, v)
    await ctx.session.flush()
    return LeadUpdateOut(lead=s.LeadRead.model_validate(lead), changed=changed)


# ====================================================================== Agent 9 - underwriting
class SubmissionIn(ToolInput):
    submission_id: str


class SubmissionContext(BaseModel):
    submission: s.SubmissionRead
    customer_name: str
    customer_email: str
    customer_type: str
    facts: FactsModel
    lead_tier: LeadTier | None = None
    lead_rep_id: str | None = None


@tool("get_submission", "Submission (risk details, loss runs, hazard feed) with the applicant's rating facts.",
      input_model=SubmissionIn, output_model=SubmissionContext, tags=("underwriting",))
async def get_submission(ctx: ToolContext, a: SubmissionIn) -> SubmissionContext:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    cust = await _get(ctx, m.Customer, sub.customer_id, "customer")
    lead = await ctx.session.get(m.Lead, sub.lead_id) if sub.lead_id else None
    return SubmissionContext(submission=s.SubmissionRead.model_validate(sub), customer_name=cust.display_name,
                             customer_email=cust.email, customer_type=str(cust.customer_type),
                             facts=_facts_model(await customer_facts(ctx, cust)),
                             lead_tier=lead.lead_tier if lead else None, lead_rep_id=lead.assigned_rep_id if lead else None)


class EvaluateIn(ToolInput):
    submission_id: str
    external_hazard_overrides: dict[str, Any] = Field(default_factory=dict)


class FindingOut(BaseModel):
    citation: str
    rule: str
    outcome: Literal["SATISFIED", "CONDITION", "REFER", "DECLINE"]
    detail: str
    condition: str | None = None
    endorsement: str | None = None


class EvaluationOut(BaseModel):
    recommendation: UWDecisionType
    appetite_fit: AppetiteFit
    risk_score: float
    findings: list[FindingOut]
    conditions: list[str]
    required_endorsements: list[str]
    min_deductibles: dict[str, float]
    data_gaps: list[str]
    watchlist_matches: int
    external_data_used: dict[str, Any]


@tool("evaluate_risk_and_appetite", "Deterministic guideline engine (UW-GEN/UW-PA/UW-HO/UW-CL): every rule that "
      "fires is returned with its citation; the recommendation is the most severe outcome (UW-GEN §6).",
      input_model=EvaluateIn, output_model=EvaluationOut, tags=("underwriting", "rules"))
async def evaluate_risk_and_appetite(ctx: ToolContext, a: EvaluateIn) -> EvaluationOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    cust = await _get(ctx, m.Customer, sub.customer_id, "customer")
    name = cust.display_name
    matches = 0
    if name:
        from app.core.normalize import normalize

        norm = normalize(WatchlistEntityType.PERSON, name)
        matches = (await ctx.session.execute(select(func.count()).select_from(m.SIUWatchlistEntry).where(
            m.SIUWatchlistEntry.entity_type == WatchlistEntityType.PERSON, m.SIUWatchlistEntry.normalized_value == norm,
            m.SIUWatchlistEntry.active.is_(True)))).scalar_one()
    cutoff = utcnow() - timedelta(days=730)
    nonpay = (await ctx.session.execute(select(func.count()).select_from(m.Policy).where(
        m.Policy.customer_id == cust.id, m.Policy.status == PolicyStatus.CANCELLED,
        m.Policy.cancellation_reason == "NON_PAYMENT", m.Policy.cancelled_at >= cutoff))).scalar_one()
    external = {**(sub.external_risk_data or {}), **a.external_hazard_overrides}
    ev = underwriting.evaluate(underwriting.UWInputs(
        lob=sub.line_of_business, state=sub.state, risk_details=sub.risk_details, loss_history=sub.loss_history or [],
        external=external, credit_tier=cust.credit_tier, watchlist_matches=matches, nonpay_cancellation_24m=bool(nonpay),
        as_of=date.today()))
    return EvaluationOut(
        recommendation=ev.recommendation, appetite_fit=ev.appetite_fit, risk_score=ev.risk_score,
        findings=[FindingOut(citation=cite(f.ref), rule=f.rule, outcome=f.outcome, detail=f.detail, condition=f.condition,
                             endorsement=f.endorsement) for f in ev.findings],
        conditions=ev.conditions, required_endorsements=ev.required_endorsements, min_deductibles=ev.min_deductibles,
        data_gaps=ev.data_gaps, watchlist_matches=matches, external_data_used=external)


class SLAOut(SLAStatus):
    priority_rank: int
    open_queue_size: int


def sla_status(received_at, due_at, now) -> tuple[float, str]:
    hours = round((due_at - now).total_seconds() / 3600, 1)
    total = max((due_at - received_at).total_seconds() / 3600, 1)
    status = "BREACHED" if hours < 0 else "AT_RISK" if hours < 0.25 * total else "ON_TRACK"
    return hours, status


@tool("monitor_submission_sla", "SLA clock and aging alert (UW-GEN §5) plus the submission's rank in the open "
      "underwriting queue (breached first, then at-risk, then priority and due time).",
      input_model=SubmissionIn, output_model=SLAOut, tags=("underwriting", "sla"))
async def monitor_submission_sla(ctx: ToolContext, a: SubmissionIn) -> SLAOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    now = utcnow()
    rows = (await ctx.session.execute(select(m.Submission.id, m.Submission.received_at, m.Submission.sla_due_at,
                                             m.Submission.priority).where(
        (m.Submission.status.in_(OPEN_SUBMISSION)) | (m.Submission.id == sub.id)))).all()
    prio = {Priority.URGENT: 0, Priority.HIGH: 1, Priority.NORMAL: 2, Priority.LOW: 3}
    order = {"BREACHED": 0, "AT_RISK": 1, "ON_TRACK": 2}

    def key(r):
        _, st = sla_status(r.received_at, r.sla_due_at, now)
        return order[st], prio[r.priority], r.sla_due_at, r.id

    ranked = sorted(rows, key=key)
    rank = next(i for i, r in enumerate(ranked, 1) if r.id == sub.id)
    hours, status = sla_status(sub.received_at, sub.sla_due_at, now)
    return SLAOut(received_at=sub.received_at, sla_due_at=sub.sla_due_at, hours_remaining=hours, status=status,
                  priority_rank=rank, open_queue_size=len(ranked))


class RouteIn(ToolInput):
    submission_id: str
    underwriter_id: str | None = None  # None: pick the best available underwriter for the line


class RouteOut(BaseModel):
    submission_number: str
    status: SubmissionStatus
    assigned_underwriter_id: str | None
    underwriter_name: str | None
    changed: bool


@tool("route_submission", "Assign the submission to an underwriter (line specialty, spare capacity) and move it to "
      "IN_REVIEW. Safe before approval: queue routing is not a decision. Idempotent.",
      input_model=RouteIn, output_model=RouteOut, side_effects=True, safe_before_approval=True, tags=("underwriting",))
async def route_submission(ctx: ToolContext, a: RouteIn) -> RouteOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    changed = False
    uw_id = a.underwriter_id or sub.assigned_underwriter_id
    if uw_id is None:
        uws = (await ctx.session.execute(select(m.StaffMember).where(
            m.StaffMember.role == StaffRole.UNDERWRITER, m.StaffMember.active.is_(True)))).scalars().all()
        ranked = sorted(uws, key=lambda u: (str(sub.line_of_business) not in (u.specialties or []),
                                            u.current_workload >= u.capacity, u.current_workload / max(u.capacity, 1),
                                            -u.performance_score, u.id))
        uw_id = ranked[0].id if ranked else None
    uw = await ctx.session.get(m.StaffMember, uw_id) if uw_id else None
    if uw is not None and sub.assigned_underwriter_id != uw.id:
        sub.assigned_underwriter_id = uw.id
        uw.current_workload += 1
        changed = True
    if sub.status == SubmissionStatus.RECEIVED:
        sub.status = SubmissionStatus.IN_REVIEW
        changed = True
    await ctx.session.flush()
    return RouteOut(submission_number=sub.submission_number, status=sub.status,
                    assigned_underwriter_id=sub.assigned_underwriter_id, underwriter_name=uw.full_name if uw else None,
                    changed=changed)


class RecordDecisionIn(ToolInput):
    decision_id: str
    submission_id: str
    decision: UWDecisionType
    appetite_fit: AppetiteFit
    risk_tier: RiskTier
    risk_score: float = Field(ge=0, le=100)
    approved_terms: dict[str, Any] = Field(default_factory=dict)
    conditions: list[str] = Field(default_factory=list)
    cited_guidelines: list[str] = Field(default_factory=list)
    rationale: str
    letter_draft: str | None = None
    decided_by: str
    is_final: bool = True


class RecordDecisionOut(BaseModel):
    decision: s.UWDecisionRead
    submission_status: SubmissionStatus
    duplicate: bool


DECISION_STATUS = {UWDecisionType.APPROVE: SubmissionStatus.APPROVED,
                   UWDecisionType.APPROVE_WITH_CONDITIONS: SubmissionStatus.APPROVED,
                   UWDecisionType.REFER: SubmissionStatus.REFERRED, UWDecisionType.DECLINE: SubmissionStatus.DECLINED}


@tool("record_uw_decision", "Record the underwriting decision (with approved terms) and move the submission to "
      "APPROVED/REFERRED/DECLINED. Idempotent per decision_id.",
      input_model=RecordDecisionIn, output_model=RecordDecisionOut, side_effects=True, tags=("underwriting",))
async def record_uw_decision(ctx: ToolContext, a: RecordDecisionIn) -> RecordDecisionOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    existing = await ctx.session.get(m.UnderwritingDecision, a.decision_id)
    if existing is not None:
        return RecordDecisionOut(decision=s.UWDecisionRead.model_validate(existing), submission_status=sub.status,
                                 duplicate=True)
    if a.is_final:  # a new final decision supersedes earlier final ones
        for prior in (await ctx.session.execute(select(m.UnderwritingDecision).where(
                m.UnderwritingDecision.submission_id == sub.id, m.UnderwritingDecision.is_final.is_(True)))).scalars():
            prior.is_final = False
    row = m.UnderwritingDecision(id=a.decision_id, decided_at=utcnow(), **a.model_dump(exclude={"decision_id"}))
    ctx.session.add(row)
    if sub.status != SubmissionStatus.QUOTED:
        sub.status = DECISION_STATUS[a.decision]
    await ctx.session.flush()
    return RecordDecisionOut(decision=s.UWDecisionRead.model_validate(row), submission_status=sub.status, duplicate=False)


# ====================================================================== Agent 3 - quote recommendation
class DecisionIn(ToolInput):
    submission_id: str | None = None
    uw_decision_id: str | None = None


@tool("get_uw_decision", "Underwriting decision by id, or the current final decision for a submission.",
      input_model=DecisionIn, output_model=s.UWDecisionRead, tags=("underwriting",))
async def get_uw_decision(ctx: ToolContext, a: DecisionIn) -> s.UWDecisionRead:
    if a.uw_decision_id:
        dec = await _get(ctx, m.UnderwritingDecision, a.uw_decision_id, "underwriting decision")
    elif a.submission_id:
        dec = (await ctx.session.execute(select(m.UnderwritingDecision).where(
            m.UnderwritingDecision.submission_id == a.submission_id, m.UnderwritingDecision.is_final.is_(True))
            .order_by(m.UnderwritingDecision.decided_at.desc()).limit(1))).scalar_one_or_none()
        if dec is None:
            raise LookupError(f"no final underwriting decision for submission {a.submission_id}")
    else:
        raise ValueError("submission_id or uw_decision_id is required")
    return s.UWDecisionRead.model_validate(dec)


class PricingIn(ToolInput):
    submission_id: str
    payment_plan: PaymentPlan = PaymentPlan.MONTHLY
    min_deductibles: dict[str, float] = Field(default_factory=dict)
    autopay: bool = False


class PricingOut(BaseModel):
    packages: list[PremiumBreakdown]
    discount_context: DiscountContext
    prior_losses_count: int
    deductible_floors_applied: dict[str, dict[str, float]]


async def _price_submission(ctx: ToolContext, sub: m.Submission, plan: PaymentPlan, floors: dict[str, float],
                            autopay: bool = False) -> PricingOut:
    cust = await _get(ctx, m.Customer, sub.customer_id, "customer")
    facts = await customer_facts(ctx, cust)
    losses = len(underwriting._losses_within(sub.loss_history or [], date.today(), 5))
    tiers = quoting.rate_tiers(lob=sub.line_of_business, state=sub.state, risk=sub.risk_details, facts=facts, plan=plan,
                               prior_losses=losses, min_deductibles=floors)
    applied = {str(t): quoting.enforce_min_deductibles(sub.line_of_business, t, floors) for t in PackageTier}
    return PricingOut(packages=[tiers[t] for t in PackageTier],
                      discount_context=quoting.discount_context(sub.line_of_business, sub.risk_details, facts, autopay=autopay),
                      prior_losses_count=losses, deductible_floors_applied={k: v for k, v in applied.items() if v})


@tool("query_pricing_engine", "Rate the Basic / Recommended / Premier packages for a submission with the applicant's "
      "discounts (PC-CAT §2-§3), enforcing the underwriter's minimum deductibles.",
      input_model=PricingIn, output_model=PricingOut, tags=("pricing",))
async def query_pricing_engine(ctx: ToolContext, a: PricingIn) -> PricingOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    return await _price_submission(ctx, sub, a.payment_plan, a.min_deductibles, a.autopay)


class GapsIn(ToolInput):
    submission_id: str
    package_tier: PackageTier


class GapOut(BaseModel):
    exposure: str
    severity: Literal["LOW", "MEDIUM", "HIGH"]
    plain_language_explanation: str
    recommended_fix: str
    citation: str | None = None


class GapsOut(BaseModel):
    gaps: list[GapOut]


@tool("detect_coverage_gaps", "Compare the applicant's exposures with what a package covers and explain any gap in "
      "plain language, citing the policy wording.",
      input_model=GapsIn, output_model=GapsOut, tags=("quoting", "rules"))
async def detect_coverage_gaps(ctx: ToolContext, a: GapsIn) -> GapsOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    cust = await _get(ctx, m.Customer, sub.customer_id, "customer")
    r = sub.risk_details
    tier = a.package_tier
    included = {c.code for c in get_product(sub.line_of_business).coverages if c.limits.get(tier) is not None}
    gaps: list[GapOut] = []
    wealthy = cust.homeowner or (cust.annual_income or 0) >= 100_000
    if sub.line_of_business is L.PERSONAL_AUTO:
        financed = [v for v in r.get("vehicles", []) if v.get("lienholder")]
        if financed and "GAP" not in included:
            gaps.append(GapOut(exposure="Loan/lease balance after a total loss", severity="MEDIUM",
                               plain_language_explanation=f"{len(financed)} financed vehicle(s): if a car is totalled, the "
                               "payout is its actual cash value, which can be less than what is still owed.",
                               recommended_fix="Add Loan/Lease Gap (Premier package)", citation=cite("PW-PA §6")))
        if tier is PackageTier.BASIC and wealthy:
            gaps.append(GapOut(exposure="Liability limits below household assets", severity="HIGH",
                               plain_language_explanation="Basic carries 30/60 bodily injury limits; a serious at-fault "
                               "accident can exceed them and put home equity and savings at risk.",
                               recommended_fix="Choose at least 100/300 (Recommended) or 250/500 (Premier)",
                               citation=cite("PW-PA §2.1")))
        if "RENT" not in included:
            gaps.append(GapOut(exposure="Transportation while the car is repaired", severity="LOW",
                               plain_language_explanation="Without rental reimbursement, a rental car after a covered "
                               "loss is paid out of pocket.", recommended_fix="Add rental reimbursement",
                               citation=cite("PW-PA §6")))
    if sub.line_of_business is L.HOMEOWNERS:
        if r.get("flood_zone") in underwriting.SPECIAL_FLOOD_ZONES:
            gaps.append(GapOut(exposure="Flood", severity="HIGH",
                               plain_language_explanation=f"The home is in flood zone {r['flood_zone']}; flood is never "
                               "covered by a homeowners policy.", recommended_fix="Quote NFIP or private flood coverage",
                               citation=cite("PW-HO §4.1")))
        if "WBU" not in included:
            gaps.append(GapOut(exposure="Sewer or drain backup", severity="MEDIUM",
                               plain_language_explanation="Water that backs up through drains or a sump pump is excluded "
                               "unless the Water Backup endorsement is added.", recommended_fix="Add Water Backup (Recommended+)",
                               citation=cite("PW-HO §4.2")))
        if date.today().year - int(r.get("year_built", date.today().year)) > 30 and "ORD" not in included:
            gaps.append(GapOut(exposure="Building-code upgrades after a loss", severity="MEDIUM",
                               plain_language_explanation="Older homes often need code upgrades when rebuilt; those costs "
                               "are excluded without Ordinance or Law coverage.", recommended_fix="Add Ordinance or Law",
                               citation=cite("PW-HO §4.6")))
        if int(r.get("roof_age_years", 0)) > underwriting.rules.HO_ROOF_AGE_ACV_ENDORSEMENT:
            gaps.append(GapOut(exposure="Roof replacement cost", severity="MEDIUM",
                               plain_language_explanation="With a roof older than 15 years, wind or hail damage to the roof "
                               "surface is paid at depreciated value, not replacement cost.",
                               recommended_fix="Budget for roof replacement; RC settlement returns once the roof is replaced",
                               citation=cite("PW-HO §3.2")))
        if tier is PackageTier.BASIC:
            gaps.append(GapOut(exposure="Personal liability", severity="MEDIUM",
                               plain_language_explanation="Basic carries $100,000 of personal liability, below the "
                               "$300,000 typical for a household and the minimum to add an umbrella.",
                               recommended_fix="Choose Recommended ($300,000) or Premier ($500,000)",
                               citation=cite("PW-HO §2.1")))
    if (cust.annual_income or 0) >= 150_000 and "UMBRELLA" not in (await customer_facts(ctx, cust)).active_lines \
            and sub.line_of_business in (L.PERSONAL_AUTO, L.HOMEOWNERS):
        gaps.append(GapOut(exposure="Excess liability", severity="MEDIUM",
                           plain_language_explanation="Household income suggests assets above standard liability limits; "
                           "an umbrella adds $1M+ of protection over auto and home.",
                           recommended_fix="Quote a Personal Umbrella", citation=cite("PC-CAT §4.2")))
    return GapsOut(gaps=gaps)


class QuoteSpec(BaseModel):
    model_config = {"extra": "forbid"}
    id: str
    package_tier: PackageTier
    risk_tier: RiskTier
    coverages: list[dict[str, Any]]
    premium_breakdown: dict[str, Any]
    total_premium: float = Field(gt=0)
    conversion_likelihood: float = Field(ge=0, le=1)


class QuotePackageIn(ToolInput):
    submission_id: str
    uw_decision_id: str
    payment_plan: PaymentPlan
    effective_date: date
    producer_id: str | None = None
    endorsements: list[str] = Field(default_factory=list)
    quotes: list[QuoteSpec] = Field(min_length=1, max_length=3)


class QuotePackageOut(BaseModel):
    quotes: list[s.QuoteRead]
    duplicate: bool


@tool("issue_quote_package", "Create the presented quotes for a submission (one per package) and mark the submission "
      "QUOTED. Idempotent per quote id.",
      input_model=QuotePackageIn, output_model=QuotePackageOut, side_effects=True, tags=("quoting",))
async def issue_quote_package(ctx: ToolContext, a: QuotePackageIn) -> QuotePackageOut:
    sub = await _get(ctx, m.Submission, a.submission_id, "submission")
    dec = await _get(ctx, m.UnderwritingDecision, a.uw_decision_id, "underwriting decision")
    if dec.submission_id != sub.id or dec.decision not in APPROVED_DECISIONS:
        raise ValueError(f"decision {dec.id} does not approve submission {sub.submission_number}")
    out, dup = [], True
    today = date.today()
    for spec in a.quotes:
        q = await ctx.session.get(m.Quote, spec.id)
        if q is None:
            dup = False
            q = m.Quote(id=spec.id, quote_number=await next_number(ctx.session, "quote"), submission_id=sub.id,
                        uw_decision_id=dec.id, customer_id=sub.customer_id, line_of_business=sub.line_of_business,
                        state=sub.state, package_tier=spec.package_tier, risk_tier=spec.risk_tier, coverages=spec.coverages,
                        premium_breakdown=spec.premium_breakdown, total_premium=spec.total_premium,
                        payment_plan=a.payment_plan, effective_date=a.effective_date,
                        expiration_date=add_months(a.effective_date, 12), valid_until=today + timedelta(days=30),
                        status=QuoteStatus.PRESENTED, producer_id=a.producer_id,
                        conversion_likelihood=spec.conversion_likelihood, endorsements=list(a.endorsements))
            ctx.session.add(q)
        out.append(q)
    sub.status = SubmissionStatus.QUOTED
    await ctx.session.flush()
    return QuotePackageOut(quotes=[s.QuoteRead.model_validate(q) for q in out], duplicate=dup)


# ====================================================================== Agent 1 - policy setup
class QuoteIn(ToolInput):
    quote_id: str


@tool("get_quote", "Quote record by id (coverages, premium, plan, endorsements, status).",
      input_model=QuoteIn, output_model=s.QuoteRead, tags=("quoting",))
async def get_quote(ctx: ToolContext, a: QuoteIn) -> s.QuoteRead:
    return s.QuoteRead.model_validate(await _get(ctx, m.Quote, a.quote_id, "quote"))


class IssuanceState(BaseModel):
    policy: s.PolicyRead | None = None
    billing_account_number: str | None = None
    welcome_sent: bool = False


@tool("find_policy_for_quote", "Existing policy, billing account and welcome status for a quote (re-delivery check).",
      input_model=QuoteIn, output_model=IssuanceState, tags=("policy_admin",))
async def find_policy_for_quote(ctx: ToolContext, a: QuoteIn) -> IssuanceState:
    pol = (await ctx.session.execute(select(m.Policy).where(m.Policy.quote_id == a.quote_id))).scalar_one_or_none()
    if pol is None:
        return IssuanceState()
    acct = (await ctx.session.execute(select(m.BillingAccount.account_number).where(
        m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    sent = (await ctx.session.execute(select(func.count()).select_from(m.Notification).where(
        m.Notification.policy_id == pol.id, m.Notification.template == "WELCOME"))).scalar_one()
    return IssuanceState(policy=s.PolicyRead.model_validate(pol), billing_account_number=acct, welcome_sent=sent > 0)


class ValidateIn(ToolInput):
    quote_id: str
    uw_decision_id: str | None = None
    payment_plan: PaymentPlan | None = None


class ValidateOut(BaseModel):
    passed: bool
    uw_decision_id: str | None
    mismatches: list[TermMismatch]
    checks_performed: list[str]


DEDUCTIBLE_WORDING = {"COLL": "PW-PA §5.1", "COMP": "PW-PA §5.2", "COV_A": "PW-HO §3.3"}
ENDORSEMENT_WORDING = {"HO-ROOF-ACV": "PW-HO §3.2", "PA-RIDESHARE-GAP": "UW-PA §4.3"}


@tool("validate_coverage_against_uw", "Compare the bound quote with the underwriter's approved terms: package tier, "
      "minimum deductibles, required endorsements, premium tolerance and payment plan. Mismatches cite the rule.",
      input_model=ValidateIn, output_model=ValidateOut, tags=("policy_admin", "rules"))
async def validate_coverage_against_uw(ctx: ToolContext, a: ValidateIn) -> ValidateOut:
    q = await _get(ctx, m.Quote, a.quote_id, "quote")
    mism: list[TermMismatch] = []
    checks = ["quote status"]
    if q.status != QuoteStatus.BOUND:
        mism.append(TermMismatch(field="quote.status", bound_value=str(q.status), approved_value="BOUND"))
    dec_id = a.uw_decision_id or q.uw_decision_id
    dec = await ctx.session.get(m.UnderwritingDecision, dec_id) if dec_id else None
    checks.append("underwriting decision")
    if dec is None:
        mism.append(TermMismatch(field="uw_decision", bound_value=None, approved_value="final approval required",
                                 guideline_citation=cite("UW-GEN §6")))
        return ValidateOut(passed=False, uw_decision_id=None, mismatches=mism, checks_performed=checks)
    if dec.submission_id != q.submission_id:
        mism.append(TermMismatch(field="uw_decision.submission_id", bound_value=q.submission_id,
                                 approved_value=dec.submission_id))
    if dec.decision not in APPROVED_DECISIONS or not dec.is_final:
        mism.append(TermMismatch(field="uw_decision.decision", bound_value=f"{dec.decision} (final={dec.is_final})",
                                 approved_value="final APPROVE / APPROVE_WITH_CONDITIONS",
                                 guideline_citation=cite("UW-GEN §6")))
    terms = dec.approved_terms or {}
    checks.append("package tier")
    tiers = terms.get("approved_package_tiers") or [t.value for t in PackageTier]
    if str(q.package_tier) not in tiers:
        mism.append(TermMismatch(field="package_tier", bound_value=str(q.package_tier), approved_value=tiers,
                                 guideline_citation=cite("PC-CAT §1.3")))
    checks.append("minimum deductibles")
    for cov in q.coverages:
        floor = (terms.get("min_deductibles") or {}).get(cov.get("code"))
        ded = cov.get("deductible")
        if floor is not None and ded is not None and float(ded) < float(floor):
            ref = DEDUCTIBLE_WORDING.get(cov["code"])
            mism.append(TermMismatch(field=f"coverages.{cov['code']}.deductible", bound_value=ded, approved_value=floor,
                                     guideline_citation=cite(ref) if ref else None))
    checks.append("required endorsements")
    for code in terms.get("required_endorsements") or []:
        if code not in (q.endorsements or []):
            ref = ENDORSEMENT_WORDING.get(code)
            mism.append(TermMismatch(field="endorsements", bound_value=q.endorsements or [], approved_value=code,
                                     guideline_citation=cite(ref) if ref else None))
    checks.append("premium tolerance")
    by_plan = (terms.get("rated_premiums_by_plan") or {}).get(str(q.payment_plan))
    rated = (by_plan or terms.get("rated_premiums") or {}).get(str(q.package_tier))
    tol = float(terms.get("premium_tolerance_pct", quoting.PREMIUM_TOLERANCE_PCT))
    if rated is not None and not quoting.within_tolerance(q.total_premium, float(rated), tol):
        mism.append(TermMismatch(field="total_premium", bound_value=q.total_premium,
                                 approved_value=f"{rated} ±{tol}%", guideline_citation=cite("PC-CAT §2.1")))
    checks.append("payment plan")
    if a.payment_plan is not None and a.payment_plan != q.payment_plan:
        mism.append(TermMismatch(field="payment_plan", bound_value=str(a.payment_plan), approved_value=str(q.payment_plan),
                                 guideline_citation=cite("SV-BIL §2.1")))
    return ValidateOut(passed=not mism, uw_decision_id=dec.id, mismatches=mism, checks_performed=checks)


class IssuePolicyIn(ToolInput):
    policy_id: str
    quote_id: str


class IssuePolicyOut(BaseModel):
    policy: s.PolicyRead
    duplicate: bool


@tool("issue_policy", "Generate the policy number and record the policy from the bound quote; converts the prospect "
      "and its lead. Idempotent per quote (one policy per quote).",
      input_model=IssuePolicyIn, output_model=IssuePolicyOut, side_effects=True, tags=("policy_admin",))
async def issue_policy(ctx: ToolContext, a: IssuePolicyIn) -> IssuePolicyOut:
    existing = (await ctx.session.execute(select(m.Policy).where(m.Policy.quote_id == a.quote_id))).scalar_one_or_none()
    if existing is not None:
        return IssuePolicyOut(policy=s.PolicyRead.model_validate(existing), duplicate=True)
    q = await _get(ctx, m.Quote, a.quote_id, "quote")
    if q.status != QuoteStatus.BOUND:
        raise ValueError(f"quote {q.quote_number} is {q.status}; only BOUND quotes are issued")
    sub = await ctx.session.get(m.Submission, q.submission_id) if q.submission_id else None
    cust = await _get(ctx, m.Customer, q.customer_id, "customer")
    risk = sub.risk_details if sub else {}
    interests = []
    if q.line_of_business is L.HOMEOWNERS and risk.get("mortgagee"):
        interests.append({"type": "MORTGAGEE", "name": risk["mortgagee"]})
    if q.line_of_business is L.PERSONAL_AUTO:
        interests += [{"type": "LIENHOLDER", "name": v["lienholder"], "vin": v["vin"]}
                      for v in risk.get("vehicles", []) if v.get("lienholder")]
    eff = max(q.effective_date, date.today())
    pol = m.Policy(
        id=a.policy_id, policy_number=await next_number(ctx.session, "policy", lob=q.line_of_business, state=q.state),
        customer_id=q.customer_id, quote_id=q.id, line_of_business=q.line_of_business,
        product_code=get_product(q.line_of_business).product_code, state=q.state, status=PolicyStatus.ACTIVE,
        risk_tier=q.risk_tier, effective_date=eff, expiration_date=add_months(eff, q.term_months),
        original_inception_date=eff, term_months=q.term_months, coverages=q.coverages, insured_risks=risk,
        endorsements=[{"code": e, "effective_date": eff.isoformat(), "source": "UW_REQUIRED"} for e in (q.endorsements or [])],
        discounts=list((q.premium_breakdown or {}).get("discounts", [])), additional_interests=interests,
        total_premium=q.total_premium, payment_plan=q.payment_plan, renewal_count=0,
        telematics_enrolled=bool(risk.get("telematics_opt_in")), documents=[], producer_id=q.producer_id,
        issued_at=utcnow())
    ctx.session.add(pol)
    if "PROSPECT" in (cust.tags or []) or "NEW_BUSINESS" not in (cust.tags or []):
        cust.tags = [t for t in (cust.tags or []) if t != "PROSPECT"] + ["NEW_BUSINESS"]
    cust.lifetime_value = round((cust.lifetime_value or 0) + q.total_premium, 2)
    if sub is not None and sub.lead_id:
        lead = await ctx.session.get(m.Lead, sub.lead_id)
        if lead is not None:
            lead.status = LeadStatus.CONVERTED
    await ctx.session.flush()
    return IssuePolicyOut(policy=s.PolicyRead.model_validate(pol), duplicate=False)


class PolicyIdIn(ToolInput):
    policy_id: str


class DocumentsOut(BaseModel):
    documents: list[GeneratedDocument]
    duplicate: bool


@tool("generate_policy_documents", "Generate the declarations, policy jacket, ID card / evidence of insurance, one "
      "form per endorsement and the welcome letter. Idempotent.",
      input_model=PolicyIdIn, output_model=DocumentsOut, side_effects=True, tags=("policy_admin", "documents"))
async def generate_policy_documents(ctx: ToolContext, a: PolicyIdIn) -> DocumentsOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    if pol.documents:
        return DocumentsOut(documents=[GeneratedDocument.model_validate(d) for d in pol.documents], duplicate=True)
    num = pol.policy_number
    proof = "ID_CARD" if pol.line_of_business in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO) else "EVIDENCE_OF_INSURANCE"
    docs = [GeneratedDocument(document_type=t, document_id=f"DOC-{num}-{t[:3]}", url=f"/documents/{num}/{t.lower()}.pdf")
            for t in ("DECLARATIONS", "POLICY_JACKET", proof)]
    docs += [GeneratedDocument(document_type="ENDORSEMENT", document_id=f"DOC-{num}-END-{e['code']}",
                               url=f"/documents/{num}/endorsement_{e['code'].lower()}.pdf") for e in pol.endorsements or []]
    docs.append(GeneratedDocument(document_type="WELCOME_LETTER", document_id=f"DOC-{num}-WEL",
                                  url=f"/documents/{num}/welcome_letter.pdf"))
    pol.documents = [d.model_dump() for d in docs]
    await ctx.session.flush()
    return DocumentsOut(documents=docs, duplicate=False)


class BillingSetupIn(ToolInput):
    policy_id: str
    billing_account_id: str
    autopay: bool = False
    payment_method: PaymentMethod = PaymentMethod.CARD


class BillingSetupOut(BaseModel):
    status: Literal["CREATED", "ALREADY_EXISTS"]
    account_number: str
    installments: int
    down_payment: float
    next_due_date: date | None


@tool("setup_billing_schedule", "Open the billing account, build the installment schedule (SV-BIL §2) and post the "
      "down payment collected at bind (SV-BIL §2.3). Idempotent per policy.",
      input_model=BillingSetupIn, output_model=BillingSetupOut, side_effects=True, tags=("billing",))
async def setup_billing_schedule(ctx: ToolContext, a: BillingSetupIn) -> BillingSetupOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    if acct is not None:
        n = (await ctx.session.execute(select(func.count()).select_from(m.BillingInstallment).where(
            m.BillingInstallment.billing_account_id == acct.id))).scalar_one()
        return BillingSetupOut(status="ALREADY_EXISTS", account_number=acct.account_number, installments=n,
                               down_payment=acct.total_paid, next_due_date=acct.next_due_date)
    sched = build_installment_schedule(pol.total_premium, pol.payment_plan, pol.effective_date, autopay=a.autopay,
                                       term_months=pol.term_months)
    acct = m.BillingAccount(id=a.billing_account_id, account_number=await next_number(ctx.session, "billing_account"),
                            customer_id=pol.customer_id, policy_id=pol.id, payment_plan=pol.payment_plan,
                            payment_method=a.payment_method, autopay_enabled=a.autopay,
                            status=BillingStatus.PAID_IN_FULL if pol.payment_plan is PaymentPlan.ANNUAL else BillingStatus.CURRENT)
    ctx.session.add(acct)
    await ctx.session.flush()
    now = utcnow()
    first = sched[0]
    down = round(first.amount + first.installment_fee, 2)
    for inst in sched:
        ctx.session.add(m.BillingInstallment(
            id=new_id(), billing_account_id=acct.id, installment_number=inst.installment_number, due_date=inst.due_date,
            amount=inst.amount, installment_fee=inst.installment_fee,
            status=InstallmentStatus.PAID if inst.installment_number == 1 else InstallmentStatus.SCHEDULED,
            paid_at=now if inst.installment_number == 1 else None))
    ctx.session.add_all([
        m.BillingTransaction(id=new_id(), billing_account_id=acct.id, transaction_type=TransactionType.CHARGE, amount=down,
                             description="Installment 1 premium + fee (down payment)", posted_at=now,
                             reference=f"INV-{acct.account_number}-1"),
        m.BillingTransaction(id=new_id(), billing_account_id=acct.id, transaction_type=TransactionType.PAYMENT,
                             amount=-down, description=f"Down payment received at bind ({a.payment_method.value})",
                             posted_at=now, reference=f"BIND-{pol.policy_number}"),
    ])
    acct.total_billed = acct.total_paid = down
    acct.balance_due = acct.past_due_amount = 0.0
    acct.next_due_date = sched[1].due_date if len(sched) > 1 else None
    await ctx.session.flush()
    return BillingSetupOut(status="CREATED", account_number=acct.account_number, installments=len(sched),
                           down_payment=down, next_due_date=acct.next_due_date)


class WelcomeIn(ToolInput):
    policy_id: str
    channels: list[Channel] = Field(default_factory=lambda: [Channel.EMAIL, Channel.SMS])


class WelcomeOut(BaseModel):
    status: Literal["SENT", "ALREADY_SENT", "SKIPPED"]
    sent: list[str]
    skipped: list[str]


@tool("dispatch_welcome_comms", "Send the welcome package on each channel (idempotency key welcome:<policy>:<channel>) "
      "and log the WELCOME interaction on the CRM timeline.",
      input_model=WelcomeIn, output_model=WelcomeOut, side_effects=True, tags=("comms",))
async def dispatch_welcome_comms(ctx: ToolContext, a: WelcomeIn) -> WelcomeOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    product = get_product(pol.line_of_business).name
    sent, skipped, dup = [], [], 0
    for ch in a.channels:
        recipient = cust.email if ch is Channel.EMAIL else cust.phone if ch in (Channel.SMS, Channel.PHONE) else None
        if not recipient:
            skipped.append(f"{ch}: no {ch.value.lower()} contact on file")
            continue
        key = f"welcome:{pol.id}:{ch.value}"
        if (await ctx.session.execute(select(m.Notification.id).where(m.Notification.idempotency_key == key))).first():
            dup += 1
            continue
        body = (f"Welcome to InsureOS, {cust.first_name or cust.display_name}! Your {product} policy {pol.policy_number} "
                f"is active from {pol.effective_date:%b %d, %Y}. Your documents are in the customer portal.")
        ctx.session.add(m.Notification(id=new_id(), idempotency_key=key, channel=ch, template="WELCOME",
                                       recipient=recipient, subject=f"Your policy {pol.policy_number}" if ch is Channel.EMAIL else None,
                                       body=body, customer_id=cust.id, policy_id=pol.id, status=NotificationStatus.SENT,
                                       sent_at=utcnow()))
        sent.append(ch.value)
    if sent:
        ctx.session.add(m.CRMInteraction(
            id=new_id(), customer_id=cust.id, policy_id=pol.id, channel=Channel.EMAIL if "EMAIL" in sent else a.channels[0],
            direction=Direction.OUTBOUND, interaction_type=InteractionType.WELCOME,
            subject=f"Welcome package - {pol.policy_number}", content=f"Welcome package sent via {', '.join(sent)}.",
            occurred_at=utcnow(), handled_by=ctx.agent_id,
            meta={"idempotency_key": f"welcome-crm:{pol.id}", "trace_id": ctx.trace_id, "run_id": ctx.run_id}))
    await ctx.session.flush()
    status = "SENT" if sent else "ALREADY_SENT" if dup else "SKIPPED"
    return WelcomeOut(status=status, sent=sent, skipped=skipped)


