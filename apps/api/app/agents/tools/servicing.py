"""Servicing tools (Phase 4, Agent 5): message signals, service context, endorsements, billing relief, cases.

Read tools never change state. Side-effect tools are idempotent: endorsements carry a pre-allocated id stored on
the policy, billing relief writes a transaction with a unique reference, cases are keyed by a pre-allocated id.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import models as m
from app.agents.runtime.tools import ToolContext, tool
from app.agents.tools.shared import ToolInput
from app.core import cross_sell, servicing
from app.core.catalog import LICENSED_STATES
from app.core.numbering import next_number
from app.core.pricing import PricingRequest, rate
from app.core.quoting import discount_context
from app.knowledge.citations import cite
from app.models.base import new_id, utcnow
from app.schemas import core as s
from app.schemas.enums import (
    BillingStatus,
    Channel,
    ClaimStatus,
    CustomerIntent,
    InstallmentStatus,
    LifeEventType,
    LineOfBusiness,
    NotificationStatus,
    PackageTier,
    PolicyStatus,
    Priority,
    ServiceCaseStatus,
    StaffRole,
    TransactionType,
)

L = LineOfBusiness
CLOSED_CLAIMS = (ClaimStatus.SETTLED, ClaimStatus.CLOSED_DENIED, ClaimStatus.CLOSED_NO_PAY)


async def _get(ctx: ToolContext, model, item_id: str, label: str):
    obj = await ctx.session.get(model, item_id)
    if obj is None:
        raise LookupError(f"{label} {item_id} not found")
    return obj


def tenure_years(since: date, today: date | None = None) -> float:
    return round(max(0.0, ((today or date.today()) - since).days / 365.25), 2)


# ---------------------------------------------------------------- message signals
class MessageIn(ToolInput):
    message: str = Field(min_length=1, max_length=5000)


@tool("analyze_customer_message", "Classify a customer message: primary intent, confidence, sentiment and secondary "
      "signals (life events for cross-sell, a new loss for FNOL, cancellation risk).",
      input_model=MessageIn, output_model=servicing.MessageSignals, tags=("nlp", "servicing"))
async def analyze_customer_message(ctx: ToolContext, a: MessageIn) -> servicing.MessageSignals:
    return servicing.analyze_message(a.message)


# ---------------------------------------------------------------- service context
class ServiceContextIn(ToolInput):
    customer_id: str | None = None
    policy_number: str | None = None
    message: str | None = Field(None, max_length=5000)


class ClaimSummary(BaseModel):
    claim_id: str
    claim_number: str
    policy_number: str
    status: str
    loss_date: date
    loss_cause: str
    estimated_loss_amount: float
    paid_amount: float
    adjuster_name: str | None
    is_open: bool


class BillingSummary(BaseModel):
    account_number: str
    status: str
    payment_plan: str
    autopay_enabled: bool
    balance_due: float
    past_due_amount: float
    next_due_date: date | None
    grace_period_end: date | None


class CustomerSummary(BaseModel):
    customer_id: str
    customer_number: str
    first_name: str | None
    display_name: str
    state: str
    preferred_channel: str
    email: str
    phone: str
    tenure_years: float
    lifetime_value: float


class ServiceContext(BaseModel):
    verified: bool
    verification_method: str | None
    customer: CustomerSummary | None
    policy: s.PolicyRead | None
    other_policies: list[str]
    billing: BillingSummary | None
    claims: list[ClaimSummary]
    open_cases: list[str]
    issues: list[str]


def _pick_policy(policies: list[m.Policy], message: str | None) -> m.Policy | None:
    active = [p for p in policies if p.status == PolicyStatus.ACTIVE] or policies
    if not active:
        return None
    t = (message or "").lower()
    hints = {L.PERSONAL_AUTO: ("car", "vehicle", "driver", "truck", "auto", "collision", "lienholder"),
             L.HOMEOWNERS: ("home", "house", "dwelling", "mortgage", "roof"),
             L.RENTERS: ("apartment", "renters", "belongings")}
    for lob, words in hints.items():
        hit = next((p for p in active if p.line_of_business == lob and any(w in t for w in words)), None)
        if hit:
            return hit
    return sorted(active, key=lambda p: (p.line_of_business != L.PERSONAL_AUTO, p.policy_number))[0]


@tool("get_service_context", "Verify the requester (SV-END §2.1) and load the customer, the policy the message is "
      "about, billing status, claims and open service cases.",
      input_model=ServiceContextIn, output_model=ServiceContext, tags=("crm", "policy_admin", "servicing"))
async def get_service_context(ctx: ToolContext, a: ServiceContextIn) -> ServiceContext:
    issues: list[str] = []
    cust = await ctx.session.get(m.Customer, a.customer_id) if a.customer_id else None
    if a.customer_id and cust is None:
        issues.append(f"customer {a.customer_id} not found")
    pol = None
    if a.policy_number:
        pol = (await ctx.session.execute(select(m.Policy).where(m.Policy.policy_number == a.policy_number))).scalar_one_or_none()
        if pol is None:
            issues.append(f"policy {a.policy_number} not found")
    verified, method = False, None
    if cust is not None and pol is not None:
        if pol.customer_id != cust.id:
            issues.append("policy does not belong to the signed-in customer")
            pol = None
        else:
            verified, method = True, "verified portal session + policy number"
    elif cust is not None:
        verified, method = True, "verified portal session"
    elif pol is not None:
        issues.append("policy number alone is one factor; date of birth needed to verify identity (SV-END §2.1)")
    policies: list[m.Policy] = []
    if cust is not None:
        policies = list((await ctx.session.execute(select(m.Policy).where(m.Policy.customer_id == cust.id))).scalars())
        pol = pol or _pick_policy(policies, a.message)
    elif pol is not None:
        cust = await ctx.session.get(m.Customer, pol.customer_id)
        policies = [pol]
    billing = None
    if pol is not None:
        acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
        if acct is not None:
            billing = BillingSummary(account_number=acct.account_number, status=str(acct.status),
                                     payment_plan=str(acct.payment_plan), autopay_enabled=acct.autopay_enabled,
                                     balance_due=acct.balance_due, past_due_amount=acct.past_due_amount,
                                     next_due_date=acct.next_due_date, grace_period_end=acct.grace_period_end)
    claims: list[ClaimSummary] = []
    case_numbers: list[str] = []
    if cust is not None:
        rows = (await ctx.session.execute(
            select(m.Claim, m.Policy.policy_number, m.StaffMember.full_name)
            .join(m.Policy, m.Policy.id == m.Claim.policy_id)
            .outerjoin(m.StaffMember, m.StaffMember.id == m.Claim.assigned_adjuster_id)
            .where(m.Claim.customer_id == cust.id).order_by(m.Claim.loss_date.desc()).limit(10))).all()
        claims = [ClaimSummary(claim_id=c.id, claim_number=c.claim_number, policy_number=pn, status=str(c.status),
                               loss_date=c.loss_date, loss_cause=str(c.loss_cause), estimated_loss_amount=c.estimated_loss_amount,
                               paid_amount=c.paid_amount, adjuster_name=adj, is_open=c.status not in CLOSED_CLAIMS)
                  for c, pn, adj in rows]
        case_numbers = list((await ctx.session.execute(select(m.ServiceCase.case_number).where(
            m.ServiceCase.customer_id == cust.id,
            m.ServiceCase.status.in_([ServiceCaseStatus.OPEN, ServiceCaseStatus.ESCALATED])))).scalars())
    summary = None
    if cust is not None:
        summary = CustomerSummary(customer_id=cust.id, customer_number=cust.customer_number, first_name=cust.first_name,
                                  display_name=cust.display_name, state=cust.state, preferred_channel=str(cust.preferred_channel),
                                  email=cust.email, phone=cust.phone, tenure_years=tenure_years(cust.customer_since),
                                  lifetime_value=cust.lifetime_value)
    return ServiceContext(verified=verified, verification_method=method, customer=summary,
                          policy=s.PolicyRead.model_validate(pol) if pol is not None else None,
                          other_policies=[p.policy_number for p in policies if pol is None or p.id != pol.id],
                          billing=billing, claims=claims, open_cases=case_numbers, issues=issues)


# ---------------------------------------------------------------- endorsements
async def _policy_facts(ctx: ToolContext, pol: m.Policy) -> servicing.PolicyFacts:
    claims = (await ctx.session.execute(select(m.Claim.status, m.Claim.loss_date).where(m.Claim.policy_id == pol.id))).all()
    year_ago = date.today() - timedelta(days=365)
    acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    return servicing.PolicyFacts(
        line_of_business=L(pol.line_of_business), state=pol.state, effective_date=pol.effective_date,
        expiration_date=pol.expiration_date, insured_risks=pol.insured_risks or {}, coverages=pol.coverages or [],
        admitted_states=LICENSED_STATES, open_claims=sum(1 for st, _ in claims if st not in CLOSED_CLAIMS),
        claims_12m=sum(1 for _, d in claims if d >= year_ago), last_claim_date=max((d for _, d in claims), default=None),
        past_due_amount=acct.past_due_amount if acct else 0.0)


def _zip_of(lob: LineOfBusiness, risk: dict[str, Any], fallback: str | None) -> str | None:
    if lob in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO):
        return risk.get("garaging_zip") or fallback
    addr = str(risk.get("property_address") or "")
    return addr[-5:] if addr[-5:].isdigit() else fallback


def _rate_policy(pol: m.Policy, cust: m.Customer, risk: dict[str, Any], coverages: list[dict[str, Any]]) -> float:
    lob = L(pol.line_of_business)
    deductibles = {c["code"]: float(c["deductible"]) for c in coverages if c.get("deductible") is not None}
    facts_lines = [str(pol.line_of_business)]
    from app.core.quoting import CustomerFacts  # local: avoid widening the module's import surface
    facts = CustomerFacts(credit_tier=cust.credit_tier, zip_code=cust.zip_code, tenure_years=tenure_years(cust.customer_since),
                          active_lines=facts_lines, claims_5y=0)
    req = PricingRequest(line_of_business=lob, state=pol.state, zip_code=_zip_of(lob, risk, cust.zip_code), risk_details=risk,
                         package_tier=PackageTier.RECOMMENDED, payment_plan=pol.payment_plan, credit_tier=cust.credit_tier,
                         deductible_overrides=deductibles, discount_context=discount_context(lob, risk, facts))
    return rate(req, date.today().year).total_premium


class EndorsementCheckIn(ToolInput):
    policy_id: str
    request: servicing.EndorsementRequest


class EndorsementCheckOut(BaseModel):
    status: Literal["PROCESSED", "REFERRED", "REJECTED", "NEEDS_INFO"]
    refer_to: str | None
    reasons: list[str]
    missing: list[str]
    citations: list[str]
    effective_date: date | None
    annual_premium_change: float
    premium_change: float  # pro-rata for the remaining term
    summary: str | None
    requires_specialist_for_premium: bool


@tool("check_endorsement_eligibility", "Apply the SV-END self-service rules to a structured change request and re-rate "
      "it (pro-rata for the remaining term). Read-only: nothing is changed.",
      input_model=EndorsementCheckIn, output_model=EndorsementCheckOut, tags=("policy_admin", "servicing"))
async def check_endorsement_eligibility(ctx: ToolContext, a: EndorsementCheckIn) -> EndorsementCheckOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    if pol.status != PolicyStatus.ACTIVE:
        return EndorsementCheckOut(status="REJECTED", refer_to=None, reasons=[f"policy is {pol.status}"], missing=[],
                                   citations=[cite("SV-END §1")], effective_date=None, annual_premium_change=0,
                                   premium_change=0, summary=None, requires_specialist_for_premium=False)
    facts = await _policy_facts(ctx, pol)
    today = date.today()
    chk = servicing.check_endorsement(a.request, facts, today)
    annual = prorated = 0.0
    summary = None
    over = False
    if chk.status in ("PROCESSED", "REFERRED") and a.request.endorsement_type != "OTHER" and not (chk.refer_to == "SALES"):
        try:
            risk, covs, _, summary = servicing.apply_endorsement(a.request, pol.insured_risks or {}, pol.coverages or [],
                                                                 pol.additional_interests or [], L(pol.line_of_business))
            before = _rate_policy(pol, cust, pol.insured_risks or {}, pol.coverages or [])
            after = _rate_policy(pol, cust, risk, covs)
            annual = round(pol.total_premium * (after / before - 1), 2) if before else 0.0
            prorated = servicing.prorate(annual, chk.effective_date or today, pol.effective_date, pol.expiration_date)
        except (ValueError, LookupError) as exc:
            chk = servicing.EndorsementCheck("REJECTED", reasons=[str(exc)], citations=chk.citations,
                                             effective_date=chk.effective_date)
    status, refer_to, reasons, cites = chk.status, chk.refer_to, list(chk.reasons), list(chk.citations)
    if status == "PROCESSED" and prorated > servicing.ENDORSEMENT_ADDITIONAL_PREMIUM_LIMIT:
        over = True
        status, refer_to = "REFERRED", "SERVICE_SPECIALIST"
        reasons.append(f"additional premium ${prorated:,.2f} for the remaining term exceeds "
                       f"${servicing.ENDORSEMENT_ADDITIONAL_PREMIUM_LIMIT:,.0f}")
        cites.append("SV-END §2.4")
    return EndorsementCheckOut(status=status, refer_to=refer_to, reasons=reasons, missing=chk.missing,
                               citations=[cite(c) for c in dict.fromkeys(cites)], effective_date=chk.effective_date,
                               annual_premium_change=annual, premium_change=prorated, summary=summary,
                               requires_specialist_for_premium=over)


class ProcessEndorsementIn(ToolInput):
    policy_id: str
    endorsement_id: str
    request: servicing.EndorsementRequest
    effective_date: date
    premium_change: float
    annual_premium_change: float = 0.0


class ProcessEndorsementOut(BaseModel):
    endorsement: dict[str, Any]
    policy: s.PolicyRead
    documents: list[dict[str, Any]]
    billing_adjustment: float
    duplicate: bool


@tool("process_routine_endorsement", "Apply a self-service endorsement to the policy (risk, coverages, interests), "
      "update the premium and billing, and issue the endorsement / ID card / evidence documents. Idempotent per "
      "endorsement_id.", input_model=ProcessEndorsementIn, output_model=ProcessEndorsementOut, side_effects=True,
      tags=("policy_admin", "billing", "documents"))
async def process_routine_endorsement(ctx: ToolContext, a: ProcessEndorsementIn) -> ProcessEndorsementOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    prior = next((e for e in pol.endorsements or [] if e.get("endorsement_id") == a.endorsement_id), None)
    if prior is not None:
        return ProcessEndorsementOut(endorsement=prior, policy=s.PolicyRead.model_validate(pol),
                                     documents=prior.get("documents", []), billing_adjustment=prior.get("premium_change", 0.0),
                                     duplicate=True)
    risk, covs, interests, summary = servicing.apply_endorsement(a.request, pol.insured_risks or {}, pol.coverages or [],
                                                                 pol.additional_interests or [], L(pol.line_of_business))
    seq = len(pol.endorsements or []) + 1
    num = pol.policy_number
    docs = [{"document_type": "ENDORSEMENT", "document_id": f"DOC-{num}-END{seq:02d}",
             "url": f"/documents/{num}/endorsement_{seq:02d}.pdf"},
            {"document_type": "DECLARATIONS", "document_id": f"DOC-{num}-DEC{seq:02d}",
             "url": f"/documents/{num}/declarations_rev{seq:02d}.pdf"}]
    if a.request.endorsement_type in ("VEHICLE_CHANGE", "DRIVER_CHANGE", "ADDRESS_CHANGE") and pol.line_of_business in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO):
        docs.append({"document_type": "ID_CARD", "document_id": f"DOC-{num}-IDC{seq:02d}", "url": f"/documents/{num}/id_card_rev{seq:02d}.pdf"})
    if a.request.endorsement_type == "MORTGAGEE_CHANGE" and a.request.interest and a.request.interest.action != "REMOVE":
        docs.append({"document_type": "EVIDENCE_OF_INSURANCE", "document_id": f"DOC-{num}-EOI{seq:02d}",
                     "url": f"/documents/{num}/evidence_rev{seq:02d}.pdf", "sent_to": a.request.interest.name})
    entry = {"endorsement_id": a.endorsement_id, "code": a.request.endorsement_type, "summary": summary,
             "effective_date": a.effective_date.isoformat(), "premium_change": a.premium_change,
             "annual_premium_change": a.annual_premium_change, "source": ctx.agent_id or "SERVICE",
             "processed_at": utcnow().isoformat(), "documents": docs}
    pol.insured_risks, pol.coverages, pol.additional_interests = risk, covs, interests
    pol.endorsements = list(pol.endorsements or []) + [entry]
    pol.documents = list(pol.documents or []) + docs
    pol.total_premium = round(pol.total_premium + a.premium_change, 2)
    if pol.renewal_premium is not None and a.annual_premium_change:
        pol.renewal_premium = round(pol.renewal_premium + a.annual_premium_change, 2)
    adj = 0.0
    if a.premium_change:
        acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
        if acct is not None:
            adj = a.premium_change
            ctx.session.add(m.BillingTransaction(
                id=new_id(), billing_account_id=acct.id, posted_at=utcnow(), amount=adj,
                transaction_type=TransactionType.CHARGE if adj > 0 else TransactionType.REFUND,
                description=f"Endorsement {seq:02d}: {summary}"[:200], reference=f"END-{a.endorsement_id[:12]}"))
            acct.total_billed = round(acct.total_billed + adj, 2)
            acct.balance_due = round(acct.balance_due + adj, 2)
    await ctx.session.flush()
    return ProcessEndorsementOut(endorsement=entry, policy=s.PolicyRead.model_validate(pol), documents=docs,
                                 billing_adjustment=adj, duplicate=False)


# ---------------------------------------------------------------- billing relief
class PolicyIdIn(ToolInput):
    policy_id: str


class ReliefOption(BaseModel):
    action: Literal["GRACE_EXTENSION", "PAYMENT_LINK", "FEE_WAIVER", "PAYMENT_PLAN_CHANGE", "NONE"]
    approved: bool
    amount: float | None
    new_due_date: date | None
    citation: str
    details: str
    requires_specialist: bool


class ReliefOptionsOut(BaseModel):
    account_number: str
    status: str
    past_due_amount: float
    grace_period_end: date | None
    days_until_cancellation_notice: int | None
    options: list[ReliefOption]


async def _billing_facts(ctx: ToolContext, pol: m.Policy, acct: m.BillingAccount) -> servicing.BillingFacts:
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    now = utcnow()
    tx = (await ctx.session.execute(select(m.BillingTransaction).where(
        m.BillingTransaction.billing_account_id == acct.id,
        m.BillingTransaction.posted_at >= now - timedelta(days=365)).order_by(m.BillingTransaction.posted_at.desc()))).scalars().all()
    nsf_6m = any(t.transaction_type == TransactionType.NSF and t.posted_at >= now - timedelta(days=183) for t in tx)
    waived = " ".join(t.description for t in tx if t.transaction_type == TransactionType.WAIVER)
    fee = next((t for t in tx if t.transaction_type in (TransactionType.FEE, TransactionType.NSF) and t.amount > 0
                and f"WAIVE-{t.id[:12]}" not in waived), None)
    late_6m = (await ctx.session.execute(select(func.count()).select_from(m.BillingInstallment).where(
        m.BillingInstallment.billing_account_id == acct.id, m.BillingInstallment.status == InstallmentStatus.PAST_DUE,
        m.BillingInstallment.due_date >= date.today() - timedelta(days=183),
        m.BillingInstallment.due_date < date.today() - timedelta(days=31)))).scalar_one()
    return servicing.BillingFacts(
        state=pol.state, status=str(acct.status), past_due_amount=acct.past_due_amount, balance_due=acct.balance_due,
        next_due_date=acct.next_due_date, grace_period_end=acct.grace_period_end,
        grace_extensions_used_12m=acct.grace_extensions_used_12m, fee_waivers_used_12m=acct.fee_waivers_used_12m,
        nsf_count_12m=acct.nsf_count_12m, nsf_within_6m=nsf_6m or acct.nsf_count_12m > 1,
        tenure_years=tenure_years(cust.customer_since), current_last_6m=late_6m == 0 and not nsf_6m,
        unwaived_fee=fee.amount if fee else None, unwaived_fee_id=fee.id if fee else None,
        autopay_enabled=acct.autopay_enabled)


@tool("get_billing_relief_options", "Billing status and the SV-BIL relief the account qualifies for: grace extension "
      "(§3.3), payment link (§3.4) and fee waiver (§4.3), each with the reason and rule.",
      input_model=PolicyIdIn, output_model=ReliefOptionsOut, tags=("billing", "servicing"))
async def get_billing_relief_options(ctx: ToolContext, a: PolicyIdIn) -> ReliefOptionsOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    if acct is None:
        raise LookupError(f"no billing account for policy {pol.policy_number}")
    f = await _billing_facts(ctx, pol, acct)
    today = date.today()
    opts = [servicing.grace_extension(f, today), servicing.payment_link(f), servicing.fee_waiver(f)]
    days = (acct.grace_period_end - today).days if acct.grace_period_end else None
    return ReliefOptionsOut(account_number=acct.account_number, status=str(acct.status), past_due_amount=acct.past_due_amount,
                            grace_period_end=acct.grace_period_end, days_until_cancellation_notice=days,
                            options=[ReliefOption(action=o.action, approved=o.approved, amount=o.amount,
                                                  new_due_date=o.new_due_date, citation=cite(o.citation), details=o.details,
                                                  requires_specialist=o.requires_specialist) for o in opts])


class ApplyReliefIn(ToolInput):
    policy_id: str
    action: Literal["GRACE_EXTENSION", "FEE_WAIVER"]
    relief_key: str = Field(min_length=8, max_length=60)
    new_grace_end: date | None = None


class ApplyReliefOut(BaseModel):
    action: str
    applied: bool
    duplicate: bool
    grace_period_end: date | None
    amount: float
    balance_due: float


@tool("apply_billing_relief", "Grant a grace extension (moves the grace-period end, SV-BIL §3.3) or waive the latest "
      "late/NSF fee (§4.3). Records a billing transaction with a unique reference; idempotent per relief_key.",
      input_model=ApplyReliefIn, output_model=ApplyReliefOut, side_effects=True, tags=("billing",))
async def apply_billing_relief(ctx: ToolContext, a: ApplyReliefIn) -> ApplyReliefOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    acct = (await ctx.session.execute(select(m.BillingAccount).where(m.BillingAccount.policy_id == pol.id))).scalar_one_or_none()
    if acct is None:
        raise LookupError(f"no billing account for policy {pol.policy_number}")
    ref = f"REL-{a.relief_key}"[:60]
    done = (await ctx.session.execute(select(m.BillingTransaction).where(
        m.BillingTransaction.billing_account_id == acct.id, m.BillingTransaction.reference == ref))).scalar_one_or_none()
    if done is not None:
        return ApplyReliefOut(action=a.action, applied=True, duplicate=True, grace_period_end=acct.grace_period_end,
                              amount=abs(done.amount), balance_due=acct.balance_due)
    now = utcnow()
    if a.action == "GRACE_EXTENSION":
        if a.new_grace_end is None:
            raise ValueError("new_grace_end is required for a grace extension")
        old = acct.grace_period_end
        acct.grace_period_end = a.new_grace_end
        acct.grace_extensions_used_12m += 1
        if acct.status == BillingStatus.PAST_DUE:
            acct.status = BillingStatus.GRACE_PERIOD
        ctx.session.add(m.BillingTransaction(id=new_id(), billing_account_id=acct.id, transaction_type=TransactionType.WAIVER,
                                             amount=0.0, posted_at=now, reference=ref,
                                             description=f"Grace extension: {old} -> {a.new_grace_end} (SV-BIL 3.3)"))
        amount = 0.0
    else:
        f = await _billing_facts(ctx, pol, acct)
        fee = await ctx.session.get(m.BillingTransaction, f.unwaived_fee_id) if f.unwaived_fee_id else None
        if fee is None:
            raise ValueError("no unwaived late/NSF fee to waive")
        amount = fee.amount
        ctx.session.add(m.BillingTransaction(id=new_id(), billing_account_id=acct.id, transaction_type=TransactionType.WAIVER,
                                             amount=-amount, posted_at=now, reference=ref,
                                             description=f"Fee waiver ({fee.description[:80]}) WAIVE-{fee.id[:12]}"))
        acct.fee_waivers_used_12m += 1
        acct.balance_due = round(max(0.0, acct.balance_due - amount), 2)
        acct.past_due_amount = round(max(0.0, acct.past_due_amount - amount), 2)
    await ctx.session.flush()
    return ApplyReliefOut(action=a.action, applied=True, duplicate=False, grace_period_end=acct.grace_period_end,
                          amount=amount, balance_due=acct.balance_due)


class PaymentLinkIn(ToolInput):
    policy_id: str
    amount: float = Field(gt=0)
    link_key: str = Field(min_length=8, max_length=60)
    channel: Channel = Channel.EMAIL


class PaymentLinkOut(BaseModel):
    url: str
    expires_at: datetime
    amount: float
    channel: str
    duplicate: bool


@tool("send_payment_link", "Send a secure one-time payment link valid 72 hours (SV-BIL §3.4). Idempotent per link_key.",
      input_model=PaymentLinkIn, output_model=PaymentLinkOut, side_effects=True, tags=("billing", "comms"))
async def send_payment_link(ctx: ToolContext, a: PaymentLinkIn) -> PaymentLinkOut:
    pol = await _get(ctx, m.Policy, a.policy_id, "policy")
    cust = await _get(ctx, m.Customer, pol.customer_id, "customer")
    key = f"paylink:{a.link_key}"
    url = f"/pay/{pol.policy_number}/{a.link_key[:16]}"
    existing = (await ctx.session.execute(select(m.Notification).where(m.Notification.idempotency_key == key))).scalar_one_or_none()
    if existing is not None:
        return PaymentLinkOut(url=url, expires_at=existing.sent_at + timedelta(hours=servicing.PAYMENT_LINK_TTL_HOURS),
                              amount=a.amount, channel=str(existing.channel), duplicate=True)
    now = utcnow()
    ch = a.channel if a.channel in (Channel.EMAIL, Channel.SMS) else Channel.EMAIL
    ctx.session.add(m.Notification(
        id=new_id(), idempotency_key=key, channel=ch, template="PAYMENT_LINK",
        recipient=cust.email if ch is Channel.EMAIL else cust.phone,
        subject=f"Secure payment link - policy {pol.policy_number}" if ch is Channel.EMAIL else None,
        body=f"Pay ${a.amount:,.2f} for policy {pol.policy_number} securely: {url} (expires in "
             f"{servicing.PAYMENT_LINK_TTL_HOURS} hours).", customer_id=cust.id, policy_id=pol.id,
        status=NotificationStatus.SENT, sent_at=now))
    await ctx.session.flush()
    return PaymentLinkOut(url=url, expires_at=now + timedelta(hours=servicing.PAYMENT_LINK_TTL_HOURS), amount=a.amount,
                          channel=ch.value, duplicate=False)


# ---------------------------------------------------------------- service cases
class CaseIn(ToolInput):
    case_id: str
    customer_id: str
    policy_id: str | None = None
    channel: Channel
    intent: CustomerIntent
    status: ServiceCaseStatus
    priority: Priority = Priority.NORMAL
    summary: str = Field(max_length=2000)
    customer_message: str | None = None
    agent_response: str | None = None
    sentiment: float | None = Field(None, ge=-1, le=1)
    assign_role: StaffRole | None = None
    resolution: str | None = None


class CaseOut(BaseModel):
    case_id: str
    case_number: str
    status: str
    assigned_to: str | None
    assigned_name: str | None
    created: bool


async def _least_loaded(ctx: ToolContext, role: StaffRole, state: str | None) -> m.StaffMember | None:
    staff = (await ctx.session.execute(select(m.StaffMember).where(m.StaffMember.role == role, m.StaffMember.active.is_(True))
                                       .order_by(m.StaffMember.employee_number))).scalars().all()
    if state:
        licensed = [x for x in staff if not x.licensed_states or state in x.licensed_states]
        staff = licensed or staff
    staff = [x for x in staff if x.current_workload < x.capacity] or list(staff)
    return min(staff, key=lambda x: (x.current_workload / max(x.capacity, 1), -x.performance_score), default=None)


@tool("upsert_service_case", "Open or update the service case for this conversation (transcript, intent, sentiment, "
      "status, assignee). Safe before approval: a case only records the conversation. Idempotent per case_id.",
      input_model=CaseIn, output_model=CaseOut, side_effects=True, safe_before_approval=True, tags=("crm", "servicing"))
async def upsert_service_case(ctx: ToolContext, a: CaseIn) -> CaseOut:
    case = await ctx.session.get(m.ServiceCase, a.case_id)
    now = utcnow()
    turns = []
    if a.customer_message:
        turns.append({"role": "customer", "at": now.isoformat(), "text": a.customer_message})
    if a.agent_response:
        turns.append({"role": "agent", "at": now.isoformat(), "text": a.agent_response, "agent_id": ctx.agent_id})
    created = case is None
    if case is None:
        cust = await _get(ctx, m.Customer, a.customer_id, "customer")
        case = m.ServiceCase(id=a.case_id, case_number=await next_number(ctx.session, "service_case"), customer_id=cust.id,
                             policy_id=a.policy_id, channel=a.channel, intent=a.intent, status=a.status, priority=a.priority,
                             summary=a.summary, transcript=turns, sentiment=a.sentiment, opened_at=now)
        ctx.session.add(case)
        if a.assign_role is not None:
            who = await _least_loaded(ctx, a.assign_role, cust.state)
            if who is not None:
                case.assigned_to = who.id
                who.current_workload += 1
    else:
        seen = {(t.get("role"), t.get("text")) for t in case.transcript or []}
        case.transcript = list(case.transcript or []) + [t for t in turns if (t["role"], t["text"]) not in seen]
        case.status, case.priority, case.summary = a.status, a.priority, a.summary
        if a.sentiment is not None:
            case.sentiment = a.sentiment
    if a.status in (ServiceCaseStatus.RESOLVED, ServiceCaseStatus.CLOSED):
        case.resolution = a.resolution or case.resolution
        case.resolved_at = case.resolved_at or now
    await ctx.session.flush()
    name = (await ctx.session.get(m.StaffMember, case.assigned_to)).full_name if case.assigned_to else None
    return CaseOut(case_id=case.id, case_number=case.case_number, status=str(case.status), assigned_to=case.assigned_to,
                   assigned_name=name, created=created)


# ---------------------------------------------------------------- life events
class LifeEventsIn(ToolInput):
    customer_id: str
    life_events: list[LifeEventType] = Field(min_length=1)
    source: str = Field("SERVICE_CHAT", max_length=40)
    event_date: date | None = None


class LifeEventsOut(BaseModel):
    customer_id: str
    added: list[str]
    life_events: list[dict[str, Any]]


@tool("record_life_events", "Record detected life events on the customer profile (skips an event already recorded "
      "within 90 days, so re-detection is idempotent).", input_model=LifeEventsIn, output_model=LifeEventsOut,
      side_effects=True, tags=("crm",))
async def record_life_events(ctx: ToolContext, a: LifeEventsIn) -> LifeEventsOut:
    cust = await _get(ctx, m.Customer, a.customer_id, "customer")
    before = list(cust.life_events or [])
    after = cross_sell.merge_life_events(before, a.life_events, a.event_date or date.today(), a.source)
    cust.life_events = after
    if any(e is LifeEventType.NEW_HOME for e in a.life_events):
        cust.homeowner = True
    await ctx.session.flush()
    return LifeEventsOut(customer_id=cust.id, added=[e["type"] for e in after[len(before):]], life_events=after)
