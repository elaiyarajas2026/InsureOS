"""Renewal retention rules (Agent 2): churn propensity, price-shock analysis and retention offers (PC-CAT §5).

The churn model is an additive, explainable score (0-100): every point comes from a named driver so the
retention specialist sees *why* an account is at risk. It is blended with the book's historical retention
rate for the same rate-change band to produce the retention probability.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from app.core import rules
from app.schemas.enums import LineOfBusiness, PaymentPlan

L = LineOfBusiness

HIGH_RISK_THRESHOLD = 60.0       # PC-CAT §5.4 T-90: high-risk accounts go to retention specialists
MEDIUM_RISK_THRESHOLD = 35.0
MINIMAL_SHOPPING_BAND = 0.05     # PC-CAT §5.3
HIGH_SHOPPING_BAND = 0.15
SEVERE_BAND = 0.25
DISCRETIONARY_OFFSET = 0.60      # share of the increase above 5% a discretionary credit offsets
DISCRETIONARY_CAP = 0.20
DEDUCTIBLE_ADJUSTMENT_SAVING = 0.12   # PC-CAT §5.1: 500 -> 1000 collision lowers physical damage ~12%
TELEMATICS_DISCOUNT = rules.DISCOUNTS["TELEMATICS"]
LOYALTY_DISCOUNT = rules.DISCOUNTS["LOYALTY_3Y"]
WINDOWS = (("T-30", 30), ("T-60", 60), ("T-90", 90))


def sweep_window(days_to_expiry: int) -> str:
    for name, limit in WINDOWS:
        if days_to_expiry <= limit:
            return name
    return "ON_DEMAND"


def rate_band(change: float) -> str:
    if change < MINIMAL_SHOPPING_BAND:
        return "UNDER_5"
    if change <= HIGH_SHOPPING_BAND:
        return "5_TO_15"
    return "OVER_15"


def price_shock_band(change: float) -> str:
    if change < MINIMAL_SHOPPING_BAND:
        return "NONE"
    if change <= HIGH_SHOPPING_BAND:
        return "MODERATE"
    if change <= SEVERE_BAND:
        return "HIGH"
    return "SEVERE"


@dataclass
class RenewalFacts:
    line_of_business: LineOfBusiness
    current_premium: float
    renewal_premium: float
    days_to_expiry: int
    tenure_years: float
    active_lines: list[str]
    payment_plan: PaymentPlan
    autopay: bool
    telematics_enrolled: bool
    engagement_score: float
    homeowner: bool
    claims_in_term: int = 0
    at_fault_claims_in_term: int = 0
    complaints_180d: int = 0
    worst_sentiment_180d: float | None = None
    past_due_amount: float = 0.0
    nsf_count_12m: int = 0
    prior_renewal_increases: int = 0           # earlier renewals with >10% increases that the customer accepted
    existing_discounts: list[str] = field(default_factory=list)
    collision_deductible: float | None = None
    physical_damage_premium: float = 0.0
    renewal_premium_estimated: bool = False

    @property
    def rate_change(self) -> float:
        return (self.renewal_premium - self.current_premium) / self.current_premium if self.current_premium else 0.0

    @property
    def bundled(self) -> bool:
        return len({x for x in self.active_lines if L(x) in rules.MULTI_POLICY_ELIGIBLE}) >= 2


@dataclass
class ChurnResult:
    score: float
    tier: str
    contributions: list[tuple[str, float]]
    band: str


def churn_score(f: RenewalFacts) -> ChurnResult:
    c: list[tuple[str, float]] = [("baseline renewal shopping propensity", 20.0)]
    chg = f.rate_change
    if chg < 0:
        c.append((f"renewal premium decreases {abs(chg):.1%}", -5.0))
    elif chg < MINIMAL_SHOPPING_BAND:
        c.append((f"rate change {chg:+.1%} is under 5% - minimal shopping (PC-CAT §5.3)", 0.0))
    elif chg <= HIGH_SHOPPING_BAND:
        c.append((f"rate change {chg:+.1%} in the 5-15% band roughly doubles lapse (PC-CAT §5.3)", 15.0))
    else:
        c.append((f"rate change {chg:+.1%} above 15% - highest churn band (PC-CAT §5.3)", 28.0 if chg <= SEVERE_BAND else 35.0))
        if not f.claims_in_term:
            c.append(("increase is not explained by a claim this term", 5.0))
    if f.bundled:
        c.append((f"bundled household ({', '.join(sorted(f.active_lines))})", -10.0))
    else:
        c.append(("single-line customer (no bundle)", 10.0))
    if f.tenure_years < 2:
        c.append((f"short tenure ({f.tenure_years:.1f} years)", 8.0))
    elif f.tenure_years > 5:
        c.append((f"long tenure ({f.tenure_years:.1f} years)", -8.0))
    if f.autopay:
        c.append(("autopay enrolled", -5.0))
    elif f.payment_plan is PaymentPlan.MONTHLY:
        c.append(("monthly payer without autopay", 3.0))
    eng = round((50.0 - f.engagement_score) / 5.0, 1)
    if eng:
        c.append((f"engagement score {f.engagement_score:.0f}/100", eng))
    if f.complaints_180d:
        c.append((f"{f.complaints_180d} complaint(s) in the last 180 days", 15.0))
    if f.worst_sentiment_180d is not None and f.worst_sentiment_180d <= -0.5:
        c.append((f"strongly negative recent sentiment ({f.worst_sentiment_180d:+.1f})", 5.0))
    if f.past_due_amount > 0:
        c.append((f"past-due balance ${f.past_due_amount:,.2f}", 5.0))
    if f.nsf_count_12m:
        c.append((f"{f.nsf_count_12m} returned payment(s) in 12 months", 5.0))
    if f.prior_renewal_increases:
        c.append(("accepted earlier double-digit renewal increases", -4.0))
    score = round(min(99.0, max(3.0, sum(v for _, v in c))), 1)
    tier = "HIGH" if score >= HIGH_RISK_THRESHOLD else "MEDIUM" if score >= MEDIUM_RISK_THRESHOLD else "LOW"
    return ChurnResult(score=score, tier=tier, contributions=c, band=rate_band(chg))


def retention_probability(score: float, band_retention: float | None) -> float:
    model = 1.0 - score / 100.0
    p = model if band_retention is None else 0.6 * model + 0.4 * band_retention
    return round(min(0.98, max(0.02, p)), 3)


@dataclass
class Offer:
    offer_code: str
    description: str
    discount_pct: float
    premium_impact: float
    citation: str
    requires_supervisor_approval: bool = False


def retention_offers(f: RenewalFacts, tier: str) -> list[Offer]:
    """PC-CAT §5.1 offers the account qualifies for, most valuable first. LOW-risk accounts on a small
    increase get none (no need to discount a customer who is not shopping)."""
    if tier == "LOW" and f.rate_change < MINIMAL_SHOPPING_BAND:
        return []
    rp = f.renewal_premium
    out: list[Offer] = []
    auto = f.line_of_business in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO)
    if not f.bundled and f.line_of_business in rules.MULTI_POLICY_ELIGIBLE:
        partner = "homeowners" if f.homeowner else "renters"
        pct = rules.DISCOUNTS["MULTI_POLICY"]
        out.append(Offer("MULTI_POLICY", f"Add a {partner} policy: {pct:.0%} multi-policy discount on this renewal",
                         pct, -round(rp * pct, 2), "PC-CAT §5.1"))
    if f.tenure_years >= 3 and not any(d.startswith("LOYALTY") for d in f.existing_discounts):
        out.append(Offer("LOYALTY_CREDIT", f"Loyalty credit for {f.tenure_years:.0f} years with us", LOYALTY_DISCOUNT,
                         -round(rp * LOYALTY_DISCOUNT, 2), "PC-CAT §5.1"))
    if auto and not f.telematics_enrolled:
        out.append(Offer("TELEMATICS", f"Enroll in telematics: {TELEMATICS_DISCOUNT:.0%} participation discount",
                         TELEMATICS_DISCOUNT, -round(rp * TELEMATICS_DISCOUNT, 2), "PC-CAT §5.1"))
    if auto and f.collision_deductible is not None and f.collision_deductible < 1000 and f.physical_damage_premium > 0:
        saving = round(f.physical_damage_premium * (rp / f.current_premium if f.current_premium else 1) * DEDUCTIBLE_ADJUSTMENT_SAVING, 2)
        out.append(Offer("DEDUCTIBLE_ADJUSTMENT", f"Raise the collision deductible from ${f.collision_deductible:,.0f} "
                         "to $1,000 (~12% lower physical-damage premium)", round(saving / rp, 4), -saving, "PC-CAT §5.1"))
    if f.payment_plan is not PaymentPlan.ANNUAL and not f.autopay:
        n = rules.INSTALLMENT_COUNT[f.payment_plan]
        fee_saving = (rules.INSTALLMENT_FEE[f.payment_plan] - (rules.INSTALLMENT_FEE_AUTOPAY_MONTHLY
                      if f.payment_plan is PaymentPlan.MONTHLY else rules.INSTALLMENT_FEE[f.payment_plan])) * n
        pct = rules.DISCOUNTS["AUTOPAY"]
        out.append(Offer("PAY_PLAN_SWITCH", f"Switch to autopay: {pct:.0%} discount plus ${fee_saving:,.0f}/yr lower "
                         "installment fees (or pay in full for 5%)", pct, -round(rp * pct + fee_saving, 2), "SV-BIL §2.2"))
    if tier == "HIGH" and f.rate_change > MINIMAL_SHOPPING_BAND:
        pct = round(min(DISCRETIONARY_CAP, (f.rate_change - MINIMAL_SHOPPING_BAND) * DISCRETIONARY_OFFSET), 3)
        if pct > 0:
            sup = pct > rules.RETENTION_DISCRETIONARY_CREDIT_AUTHORITY
            out.append(Offer("DISCRETIONARY_CREDIT",
                             f"Discretionary retention credit of {pct:.1%} offsetting part of the {f.rate_change:.1%} increase"
                             + (" - above the 10% standard authority, needs Supervisor approval" if sup else ""),
                             pct, -round(rp * pct, 2), "PC-CAT §5.2", requires_supervisor_approval=sup))
    out.sort(key=lambda o: o.premium_impact)
    return out


def premium_drivers(f: RenewalFacts, state: str) -> list[str]:
    chg = f.rate_change
    drivers = []
    if f.renewal_premium_estimated:
        drivers.append("renewal premium not yet filed for this term - indicated at the book trend")
    if f.at_fault_claims_in_term:
        drivers.append(f"{f.at_fault_claims_in_term} at-fault claim(s) this term carry a surcharge at renewal")
    elif f.claims_in_term:
        drivers.append(f"{f.claims_in_term} claim(s) this term affect the loss-history factor")
    if chg > 0:
        drivers.append(f"base-rate and loss-cost trend for {f.line_of_business.value.replace('_', ' ').title()} in {state}")
    if chg < 0:
        drivers.append("improved rating factors / earned discounts at renewal")
    return drivers


@dataclass
class OutreachPlan:
    notice_status: str
    steps: list[str]


def outreach_plan(tier: str, days_to_expiry: int, offers: list[Offer], renewal_date: date) -> OutreachPlan:
    """PC-CAT §5.4 cadence: T-90 scoring + specialist assignment, T-60 offer, T-30 notice / save call."""
    if days_to_expiry > 90:
        return OutreachPlan("NOT_DUE", [f"Renewal on {renewal_date:%b %d, %Y} is outside the T-90 window; re-score at T-90"])
    top = ", ".join(o.offer_code for o in offers[:3]) or "no offer needed"
    if tier == "HIGH":
        steps = ["T-90: assign to a retention specialist; review churn drivers before contact",
                 f"T-60: personal call presenting offers ({top})",
                 "T-30: final save call; renewal notice is held for the specialist (suppressed from automation)"]
        if any(o.requires_supervisor_approval for o in offers):
            steps.insert(1, "Obtain Supervisor approval for the discretionary credit above 10% (PC-CAT §5.2)")
        return OutreachPlan("SUPPRESSED_FOR_AGENT_OUTREACH", steps)
    if tier == "MEDIUM":
        steps = [f"T-60: personalized email with retention offers ({top})", "T-30: automated renewal notice",
                 "Escalate to a retention specialist if the customer engages about price"]
    else:
        steps = ["T-30: automated renewal notice", "No proactive outreach needed; monitor for service signals"]
    return OutreachPlan("SENT" if days_to_expiry <= 30 else "SCHEDULED", steps)
