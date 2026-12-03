"""Shared pricing context for an underwriting submission (used by Agents 9, 3 and 1).

Agent 9 stores rated premiums in the approved terms, Agent 3 builds the quotes and Agent 1 validates the
bound premium against the approved terms, so all three must rate a submission identically. This module is
the single place that turns a submission plus customer facts into a PricingRequest.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.core import rules
from app.core.pricing import DiscountContext, PremiumBreakdown, PricingRequest, rate
from app.schemas.enums import CreditTier, LineOfBusiness, PackageTier, PaymentPlan

PREMIUM_TOLERANCE_PCT = 5.0


@dataclass
class CustomerFacts:
    credit_tier: CreditTier = CreditTier.GOOD
    zip_code: str | None = None
    tenure_years: float = 0.0
    active_lines: list[str] = field(default_factory=list)
    claims_5y: int = 0


def discount_context(lob: LineOfBusiness, risk: dict[str, Any], facts: CustomerFacts, *, autopay: bool = False) -> DiscountContext:
    eligible = {str(x) for x in rules.MULTI_POLICY_ELIGIBLE}
    multi = str(lob) in eligible and any(line in eligible and line != str(lob) for line in facts.active_lines)
    protective = bool(risk.get("monitored_alarm") or any(
        isinstance(v, dict) and v.get("anti_theft") for v in risk.get("vehicles", [])))
    tenure = int(facts.tenure_years)
    return DiscountContext(multi_policy=multi, autopay=autopay, telematics=bool(risk.get("telematics_opt_in")),
                           loyalty_years=tenure, claims_free_years=tenure if facts.claims_5y == 0 else 0,
                           protective_devices=protective)


def pricing_request(*, lob: LineOfBusiness, state: str, risk: dict[str, Any], facts: CustomerFacts, tier: PackageTier,
                    plan: PaymentPlan, prior_losses: int = 0, deductibles: dict[str, float] | None = None,
                    autopay: bool = False) -> PricingRequest:
    return PricingRequest(line_of_business=lob, state=state, zip_code=facts.zip_code, risk_details=risk,
                          package_tier=tier, payment_plan=plan, credit_tier=facts.credit_tier,
                          prior_losses_count=prior_losses, deductible_overrides=deductibles or {},
                          discount_context=discount_context(lob, risk, facts, autopay=autopay))


def enforce_min_deductibles(lob: LineOfBusiness, tier: PackageTier, min_deductibles: dict[str, float]) -> dict[str, float]:
    """Deductible overrides that lift any package default below the UW minimum up to that minimum."""
    from app.core.catalog import get_product

    out = {}
    for cov in get_product(lob).coverages:
        default = cov.deductibles.get(tier)
        floor = min_deductibles.get(cov.code)
        if floor is not None and default is not None and default < floor:
            out[cov.code] = floor
    return out


def rate_tiers(*, lob: LineOfBusiness, state: str, risk: dict[str, Any], facts: CustomerFacts, plan: PaymentPlan,
               prior_losses: int, min_deductibles: dict[str, float], as_of: date | None = None) -> dict[PackageTier, PremiumBreakdown]:
    year = (as_of or date.today()).year
    return {t: rate(pricing_request(lob=lob, state=state, risk=risk, facts=facts, tier=t, plan=plan,
                                    prior_losses=prior_losses,
                                    deductibles=enforce_min_deductibles(lob, t, min_deductibles)), year)
            for t in PackageTier}


def within_tolerance(actual: float, expected: float, pct: float = PREMIUM_TOLERANCE_PCT) -> bool:
    if expected <= 0:
        return False
    return abs(actual - expected) / expected * 100 <= pct
