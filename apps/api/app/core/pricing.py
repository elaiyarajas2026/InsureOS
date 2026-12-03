"""Deterministic Pricing Engine (mock rating engine).

premium(coverage) = base_rate x exposure(coverage) x common_factors x coverage_factor
                    x tier limit factor x deductible factor
total = max(sum(coverages) - discounts, product.min_premium) + policy fee

Rating factors are documented in knowledge base doc PC-CAT §2 (rating overview).
"""
from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core import rules
from app.core.catalog import CoverageDef, ProductDef, get_product
from app.schemas.enums import CreditTier, LineOfBusiness, PackageTier, PaymentPlan, RiskTier
from app.schemas.risk import (
    CommercialAutoRisk,
    CommercialPropertyRisk,
    CyberRisk,
    HomeownersRisk,
    PersonalAutoRisk,
    RentersRisk,
    TermLifeRisk,
    UmbrellaRisk,
    ValuableArticlesRisk,
    validate_risk_details,
)

L = LineOfBusiness


# ----------------------------------------------------------------------------- contracts
class DiscountContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    multi_policy: bool = False
    autopay: bool = False
    telematics: bool = False
    loyalty_years: int = Field(0, ge=0)
    claims_free_years: int = Field(0, ge=0)
    protective_devices: bool = False


class PricingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_of_business: LineOfBusiness
    state: str = Field(min_length=2, max_length=2)
    zip_code: str | None = None
    risk_details: dict[str, Any]
    package_tier: PackageTier = PackageTier.RECOMMENDED
    payment_plan: PaymentPlan = PaymentPlan.ANNUAL
    credit_tier: CreditTier = CreditTier.GOOD
    prior_losses_count: int = Field(0, ge=0)
    deductible_overrides: dict[str, float] = Field(default_factory=dict)
    discount_context: DiscountContext = Field(default_factory=DiscountContext)


class CoveragePremium(BaseModel):
    code: str
    name: str
    limit: str
    deductible: float | None = None
    premium: float


class AppliedDiscount(BaseModel):
    code: str
    pct: float
    amount: float


class PremiumBreakdown(BaseModel):
    product_code: str
    line_of_business: LineOfBusiness
    state: str
    package_tier: PackageTier
    risk_tier: RiskTier
    composite_risk_factor: float
    rating_factors: dict[str, float]
    coverages: list[CoveragePremium]
    base_premium: float
    discounts: list[AppliedDiscount]
    discount_total: float
    minimum_premium_applied: bool
    policy_fee: float
    total_premium: float


# ----------------------------------------------------------------------------- tables
STATE_FACTORS: dict[str, float] = {
    "AZ": 1.00, "CA": 1.12, "CO": 1.08, "FL": 1.28, "GA": 1.04, "IL": 0.98,
    "NC": 0.90, "NY": 1.22, "OH": 0.88, "PA": 0.96, "TX": 1.10, "WA": 1.02,
}
# Line-specific state relativities (e.g. FL/TX wind, CO hail on property)
STATE_LOB_OVERRIDES: dict[tuple[L, str], float] = {
    (L.HOMEOWNERS, "FL"): 1.55, (L.HOMEOWNERS, "TX"): 1.32, (L.HOMEOWNERS, "CO"): 1.25,
    (L.PERSONAL_AUTO, "NY"): 1.35, (L.PERSONAL_AUTO, "FL"): 1.40, (L.PERSONAL_AUTO, "OH"): 0.85,
}
CREDIT_FACTORS = {CreditTier.EXCELLENT: 0.85, CreditTier.GOOD: 1.0, CreditTier.FAIR: 1.15, CreditTier.POOR: 1.38}
NO_CREDIT_LINES = {L.TERM_LIFE, L.COMMERCIAL_AUTO, L.COMMERCIAL_PROPERTY, L.BUSINESS_OWNERS, L.CYBER, L.VALUABLE_ARTICLES}
NO_GEO_LINES = {L.TERM_LIFE, L.VALUABLE_ARTICLES}
PROPERTY_CONSTRUCTION = {"FRAME": 1.08, "MASONRY": 0.94, "MASONRY_VENEER": 0.98, "FIRE_RESISTIVE": 0.88}
COMMERCIAL_CONSTRUCTION = {"FRAME": 1.35, "JOISTED_MASONRY": 1.10, "NON_COMBUSTIBLE": 0.95, "MASONRY_NON_COMBUSTIBLE": 0.88, "FIRE_RESISTIVE": 0.80}
COMMERCIAL_CLASS = {
    "OFFICE": 0.85, "PROFESSIONAL_SERVICES": 0.85, "MEDICAL_OFFICE": 0.95, "RETAIL": 1.0, "WHOLESALE": 1.05,
    "ARTISAN_CONTRACTOR": 1.10, "HABITATIONAL": 1.20, "MANUFACTURING_LIGHT": 1.25, "AUTO_REPAIR": 1.35, "RESTAURANT": 1.45,
}
ITEM_RATES_PER_100 = {"JEWELRY": 1.20, "WATCHES": 1.00, "FINE_ART": 0.25, "COLLECTIBLES": 0.45, "CAMERAS": 1.50, "MUSICAL_INSTRUMENTS": 0.60}
HEALTH_CLASS = {"PREFERRED_PLUS": 0.75, "PREFERRED": 0.90, "STANDARD_PLUS": 1.0, "STANDARD": 1.20, "TABLE_RATED": 1.80}
TERM_FACTOR = {10: 0.70, 15: 0.85, 20: 1.0, 30: 1.45}
WEIGHT_CLASS = {"LIGHT": 1.0, "MEDIUM": 1.45, "HEAVY": 2.10, "EXTRA_HEAVY": 2.60}
PHYSICAL_DAMAGE = {"COLL", "COMP"}


def _r(x: float, nd: int = 4) -> float:
    return round(x, nd)


def protection_class_factor(pc: int) -> float:
    return 0.92 if pc <= 4 else 1.0 if pc <= 7 else {8: 1.15, 9: 1.35}.get(pc, 1.55)


def territory_factor(zip_code: str | None) -> float:
    """Deterministic zip-based territory relativity in [0.92, 1.12]."""
    if not zip_code or not zip_code[:5].isdigit():
        return 1.0
    return _r(0.92 + (int(zip_code[:5]) % 21) / 100)


def deductible_factor(deductible: float | None, base: float) -> float:
    if deductible is None:
        return 1.0
    if deductible <= 0:
        return 1.12
    return _r((base / deductible) ** 0.18)


def driver_factor(age: int) -> float:
    if age < 21:
        return 1.65
    if age < 25:
        return 1.30
    if age < 65:
        return 1.0
    if age < 75:
        return 1.06
    return 1.22


# ----------------------------------------------------------------------------- per-LOB rating
RatingParts = tuple[dict[str, float], dict[str, float], dict[str, float]]  # (common factors, exposure, coverage factors)


def _rate_personal_auto(r: PersonalAutoRisk) -> RatingParts:
    worst = 1.0
    for d in r.drivers:
        f = driver_factor(d.age) * (1 + 0.22 * d.at_fault_accidents_3y) * (1 + 0.10 * d.violations_3y)
        if d.dui_5y:
            f *= 1.8
        worst = max(worst, f)
    usage = {"PLEASURE": 0.95, "COMMUTE": 1.05, "BUSINESS": 1.15, "RIDESHARE": 1.25}
    n = len(r.vehicles)
    pd_exposure = sum((v.value / 30_000) ** 0.65 * usage[v.usage] for v in r.vehicles)
    comp_exposure = sum((v.value / 30_000) ** 0.65 * (0.9 if v.anti_theft else 1.0) for v in r.vehicles)
    avg_miles = sum(v.annual_mileage for v in r.vehicles) / n
    common = {
        "driver_profile": _r(worst),
        "annual_mileage": 1.08 if avg_miles > 15_000 else 0.95 if avg_miles < 7_500 else 1.0,
        "insurance_lapse": 1.12 if r.prior_insurance_lapse_days > rules.PA_MAX_LAPSE_DAYS_AUTO_APPROVE else 1.0,
        "multi_car": 0.92 if n > 1 else 1.0,
    }
    exposure = {c: float(n) for c in ("BI", "PD", "UM", "MED", "RENT", "ROAD", "GAP", "NEWCAR")}
    exposure["COLL"] = _r(pd_exposure)
    exposure["COMP"] = _r(comp_exposure)
    return common, exposure, {}


def _rate_homeowners(r: HomeownersRisk, as_of_year: int) -> RatingParts:
    age = as_of_year - r.year_built
    roof = 1.25 if r.roof_age_years > 20 else 1.12 if r.roof_age_years > 15 else 1.0
    roof *= {"WOOD_SHAKE": 1.20, "METAL": 0.92, "TILE": 0.95, "SLATE": 0.93}.get(r.roof_type, 1.0)
    common = {
        "construction": PROPERTY_CONSTRUCTION[r.construction],
        "protection_class": protection_class_factor(r.protection_class),
        "roof": _r(roof),
        "dwelling_age": 1.12 if age > 50 else 1.05 if age > 30 else 1.0,
        "wildfire": _r(1 + max(0, r.wildfire_score - 40) / 100),
        "coastal": 1.40 if r.distance_to_coast_miles < 1 else 1.18 if r.distance_to_coast_miles < 5 else 1.0,
        "systems_updates": 1.0 if (r.updated_electrical and r.updated_plumbing) else 1.08,
        "wood_stove": 1.05 if r.wood_stove else 1.0,
        "occupancy": {"OWNER": 1.0, "SEASONAL": 1.15, "TENANT_OCCUPIED": 1.10}[r.occupancy],
    }
    liab = 1.0
    if r.swimming_pool:
        liab *= 1.08
    if r.trampoline:
        liab *= 1.15
    if r.dog_breed and r.dog_breed.upper() in rules.HO_REFER_DOG_BREEDS:
        liab *= 1.20
    per_k = r.coverage_a_dwelling / 1000
    exposure = {"COV_A": per_k, "COV_B": per_k, "COV_C": per_k, "COV_D": per_k}
    for c in ("COV_E", "COV_F", "WBU", "ORD", "EQB", "SVC"):
        exposure[c] = 1.0
    exposure["ORD"] = max(1.0, per_k / 300)
    cov_factors = {"COV_E": _r(liab), "COV_F": _r(liab)}
    return common, exposure, cov_factors


def _rate_renters(r: RentersRisk) -> RatingParts:
    common = {
        "construction": PROPERTY_CONSTRUCTION[r.construction],
        "protection_class": protection_class_factor(r.protection_class),
    }
    exposure = {"COV_C": r.coverage_c_personal_property / 1000, "COV_D": 1.0, "COV_E": 1.0, "COV_F": 1.0, "IDT": 1.0}
    liab = 1.2 if r.dog_breed and r.dog_breed.upper() in rules.HO_REFER_DOG_BREEDS else 1.0
    return common, exposure, {"COV_E": liab}


def _rate_umbrella(r: UmbrellaRisk) -> RatingParts:
    exp = 1 + 0.15 * max(0, r.vehicles_count - 1) + 0.35 * r.youthful_drivers + 0.10 * max(0, r.properties_count - 1)
    exp += 0.20 if r.watercraft else 0
    exp += 0.05 if r.swimming_pool else 0
    return {}, {"UMB": _r(exp)}, {}


def _rate_term_life(r: TermLifeRisk) -> RatingParts:
    common = {
        "age": _r(1.085 ** (r.insured_age - 35)),
        "tobacco": 2.4 if r.tobacco_user else 1.0,
        "health_class": HEALTH_CLASS[r.health_class],
        "term_length": TERM_FACTOR[r.term_years],
        "avocation": 1.25 if r.hazardous_avocation else 1.0,
    }
    return common, {"DB": r.face_amount / 1000, "WOP": 0.0, "ADB": 0.0, "CHILD": 1.0}, {"CHILD": 1 / math.prod(common.values())}


def _rate_valuables(r: ValuableArticlesRisk) -> RatingParts:
    exp = sum(i.appraised_value / 100 * ITEM_RATES_PER_100[i.category] * (1.05 if i.appraisal_age_years > 5 else 1.0) for i in r.items)
    common = {"safe": 0.85 if r.stored_in_safe else 1.0, "alarm": 0.92 if r.monitored_alarm else 1.0}
    return common, {"SCHED": _r(exp, 2)}, {}


def _rate_cyber(r: CyberRisk) -> RatingParts:
    if r.insured_type == "HOUSEHOLD":
        base = 120.0
    else:
        base = 450 + r.annual_revenue / 1000 * 0.9 + r.records_held / 1000 * 2
    common = {
        "mfa": 0.85 if r.mfa_enabled else 1.15,
        "backups": 0.90 if r.offline_backups else 1.05,
        "prior_incidents": _r(1 + 0.25 * r.prior_incidents_3y),
    }
    return common, {c: _r(base, 2) for c in ("BREACH", "EXTORT", "FTF", "CYLIAB")}, {}


def _rate_commercial_auto(r: CommercialAutoRisk) -> RatingParts:
    radius = 0.95 if r.radius_miles <= 50 else 1.0 if r.radius_miles <= 200 else 1.15 if r.radius_miles <= 500 else 1.35
    common = {
        "radius": radius,
        "hazmat": 1.6 if r.hazmat else 1.0,
        "driver_quality": _r(1 + 0.5 * r.drivers_with_major_violations / r.drivers_count),
        "experience": 1.15 if r.years_in_business < 3 else 1.0,
        "fleet_size": 0.93 if len(r.vehicles) >= 10 else 1.0,
    }
    liab = sum(WEIGHT_CLASS[v.weight_class] for v in r.vehicles)
    pd = sum((v.value / 40_000) ** 0.65 * WEIGHT_CLASS[v.weight_class] ** 0.5 for v in r.vehicles)
    n = float(len(r.vehicles))
    return common, {"CSL": _r(liab), "UM": n, "COLL": _r(pd), "COMP": _r(pd), "HNOA": 1.0}, {}


def _rate_commercial_property(r: CommercialPropertyRisk, lob: L, as_of_year: int) -> RatingParts:
    common = {
        "construction": COMMERCIAL_CONSTRUCTION[r.construction],
        "protection_class": protection_class_factor(r.protection_class),
        "sprinklers": 0.80 if r.sprinklered else 1.0,
        "occupancy_class": COMMERCIAL_CLASS.get(r.business_class, 1.30),
        "building_age": 1.10 if as_of_year - r.year_built > 50 else 1.0,
        "wildfire": _r(1 + max(0, r.wildfire_score - 40) / 100),
        "experience": 1.10 if r.years_in_business < 3 else 1.0,
    }
    if lob is L.BUSINESS_OWNERS:
        exposure = {
            "PROP": (r.building_value + r.business_personal_property) / 100,
            "GL": r.annual_revenue / 1000,
            "BI_EE": r.annual_revenue / 1000,
            "EPLI": _r(max(1.0, (r.employees / 10) ** 0.5)),
            "DATA": 1.0,
        }
    else:
        bi_limit = r.business_income_limit or r.annual_revenue * 0.3
        exposure = {"BLDG": r.building_value / 100, "BPP": r.business_personal_property / 100, "BI_EE": bi_limit / 100, "EQB": 1.0}
    return common, exposure, {}


# ----------------------------------------------------------------------------- engine
def _risk_tier(composite: float) -> RiskTier:
    if composite <= 0.95:
        return RiskTier.PREFERRED
    if composite <= 1.35:
        return RiskTier.STANDARD
    return RiskTier.NON_STANDARD


def _coverage_limit(cov: CoverageDef, tier: PackageTier) -> str | None:
    return cov.limits.get(tier)


def rate(req: PricingRequest, as_of_year: int = 2026) -> PremiumBreakdown:
    """Rate a single package. Pure function: same request => same premium."""
    lob = req.line_of_business
    product: ProductDef = get_product(lob)
    risk = validate_risk_details(lob, req.risk_details)

    match lob:
        case L.PERSONAL_AUTO:
            common, exposure, cov_f = _rate_personal_auto(risk)  # type: ignore[arg-type]
        case L.HOMEOWNERS:
            common, exposure, cov_f = _rate_homeowners(risk, as_of_year)  # type: ignore[arg-type]
        case L.RENTERS:
            common, exposure, cov_f = _rate_renters(risk)  # type: ignore[arg-type]
        case L.UMBRELLA:
            common, exposure, cov_f = _rate_umbrella(risk)  # type: ignore[arg-type]
        case L.TERM_LIFE:
            common, exposure, cov_f = _rate_term_life(risk)  # type: ignore[arg-type]
        case L.VALUABLE_ARTICLES:
            common, exposure, cov_f = _rate_valuables(risk)  # type: ignore[arg-type]
        case L.CYBER:
            common, exposure, cov_f = _rate_cyber(risk)  # type: ignore[arg-type]
        case L.COMMERCIAL_AUTO:
            common, exposure, cov_f = _rate_commercial_auto(risk)  # type: ignore[arg-type]
        case _:
            common, exposure, cov_f = _rate_commercial_property(risk, lob, as_of_year)  # type: ignore[arg-type]

    factors: dict[str, float] = {}
    if lob not in NO_GEO_LINES:
        factors["state"] = STATE_LOB_OVERRIDES.get((lob, req.state), STATE_FACTORS.get(req.state, 1.0))
        factors["territory"] = territory_factor(req.zip_code)
    if lob not in NO_CREDIT_LINES:
        factors["credit_tier"] = CREDIT_FACTORS[req.credit_tier]
    if lob is not L.TERM_LIFE:
        factors["prior_losses"] = _r(min(1.6, 1 + 0.12 * req.prior_losses_count))
    factors.update(common)
    composite = _r(math.prod(factors.values()))
    # Risk tier reflects the insured risk itself, not geography (state/territory are pure rate relativities).
    risk_only = _r(math.prod(v for k, v in factors.items() if k not in ("state", "territory")))

    is_property = lob in (L.HOMEOWNERS, L.RENTERS, L.COMMERCIAL_PROPERTY, L.BUSINESS_OWNERS)
    ded_base = 1000.0 if is_property or lob is L.COMMERCIAL_AUTO else 500.0

    coverages: list[CoveragePremium] = []
    for cov in product.coverages:
        limit = _coverage_limit(cov, req.package_tier)
        if limit is None:
            continue
        deductible = req.deductible_overrides.get(cov.code, cov.deductibles.get(req.package_tier))
        prem = (
            cov.base_rate
            * exposure.get(cov.code, 1.0)
            * composite
            * cov_f.get(cov.code, 1.0)
            * cov.limit_factors.get(req.package_tier, 1.0)
            * deductible_factor(deductible, ded_base)
        )
        coverages.append(CoveragePremium(code=cov.code, name=cov.name, limit=limit, deductible=deductible, premium=round(prem, 2)))

    base = round(sum(c.premium for c in coverages), 2)

    # discounts (PC-CAT §3) - capped at MAX_TOTAL_DISCOUNT
    ctx = req.discount_context
    wanted: list[str] = []
    if ctx.multi_policy and lob in rules.MULTI_POLICY_ELIGIBLE:
        wanted.append("MULTI_POLICY")
    if req.payment_plan is PaymentPlan.ANNUAL:
        wanted.append("PAID_IN_FULL")
    elif ctx.autopay:
        wanted.append("AUTOPAY")
    if ctx.telematics and lob is L.PERSONAL_AUTO:
        wanted.append("TELEMATICS")
    if ctx.loyalty_years >= 3:
        wanted.append("LOYALTY_3Y")
    if ctx.claims_free_years >= 5 and not product.is_commercial and lob is not L.TERM_LIFE:
        wanted.append("CLAIMS_FREE_5Y")
    if ctx.protective_devices and lob in (L.HOMEOWNERS, L.RENTERS, L.PERSONAL_AUTO):
        wanted.append("PROTECTIVE_DEVICES")
    remaining = rules.MAX_TOTAL_DISCOUNT
    discounts: list[AppliedDiscount] = []
    for code in wanted:
        pct = min(rules.DISCOUNTS[code], remaining)
        if pct <= 0:
            break
        remaining = round(remaining - pct, 4)
        discounts.append(AppliedDiscount(code=code, pct=pct, amount=round(base * pct, 2)))
    discount_total = round(sum(d.amount for d in discounts), 2)

    net = round(base - discount_total, 2)
    min_applied = net < product.min_premium
    net = max(net, product.min_premium)
    total = round(net + rules.POLICY_FEE, 2)

    return PremiumBreakdown(
        product_code=product.product_code,
        line_of_business=lob,
        state=req.state,
        package_tier=req.package_tier,
        risk_tier=_risk_tier(risk_only),
        composite_risk_factor=composite,
        rating_factors=factors,
        coverages=coverages,
        base_premium=base,
        discounts=discounts,
        discount_total=discount_total,
        minimum_premium_applied=min_applied,
        policy_fee=rules.POLICY_FEE,
        total_premium=total,
    )


def rate_packages(req: PricingRequest, as_of_year: int = 2026) -> list[PremiumBreakdown]:
    """Good / Better / Best (BASIC / RECOMMENDED / PREMIER) packages."""
    return [rate(req.model_copy(update={"package_tier": t}), as_of_year) for t in PackageTier]
