"""Deterministic underwriting rules engine (UW-GEN, UW-PA, UW-HO, UW-CL).

Every rule that fires produces a Finding carrying the guideline reference it enforces, so Agent 9's
recommendation is fully explainable: the decision is the most severe outcome among the findings
(DECLINE > REFER > CONDITION > SATISFIED), exactly as UW-GEN §6 defines the decision types.
The engine is pure (no I/O); the agent's tools gather the inputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from app.core import rules
from app.schemas.enums import AppetiteFit, CreditTier, LineOfBusiness, RiskTier, UWDecisionType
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
Outcome = Literal["SATISFIED", "CONDITION", "REFER", "DECLINE"]
SEVERITY: dict[str, int] = {"SATISFIED": 0, "CONDITION": 1, "REFER": 2, "DECLINE": 3}
WATER_CAUSES = {"WATER_DAMAGE", "WATER", "PLUMBING", "FREEZE"}
COASTAL_WIND_STATES = ("FL", "TX", "NC", "GA")
SPECIAL_FLOOD_ZONES = ("A", "AE", "V", "VE")

# Minimum deductibles the binding must respect, per coverage code (enforced again by Agent 1).
MIN_DEDUCTIBLES: dict[LineOfBusiness, dict[str, float]] = {
    L.PERSONAL_AUTO: {"COLL": 500.0, "COMP": 250.0},
    L.HOMEOWNERS: {"COV_A": 1000.0},
}


@dataclass
class Finding:
    ref: str              # short guideline reference, e.g. "UW-HO §4.1"
    rule: str             # what the rule checks, in words
    outcome: Outcome
    detail: str           # what was observed on this submission
    condition: str | None = None
    endorsement: str | None = None
    score: float = 0.0    # contribution to the 0-100 risk score


@dataclass
class UWInputs:
    lob: LineOfBusiness
    state: str
    risk_details: dict[str, Any]
    loss_history: list[dict[str, Any]] = field(default_factory=list)
    external: dict[str, Any] = field(default_factory=dict)
    credit_tier: CreditTier = CreditTier.GOOD
    watchlist_matches: int = 0
    nonpay_cancellation_24m: bool = False
    as_of: date = field(default_factory=date.today)


@dataclass
class UWEvaluation:
    recommendation: UWDecisionType
    appetite_fit: AppetiteFit
    risk_score: float
    findings: list[Finding]
    conditions: list[str]
    required_endorsements: list[str]
    min_deductibles: dict[str, float]
    data_gaps: list[str]

    @property
    def refs(self) -> list[str]:
        return list(dict.fromkeys(f.ref for f in self.findings))

    @property
    def adverse(self) -> list[Finding]:
        return [f for f in self.findings if f.outcome in ("REFER", "DECLINE")]


def _sat(ref: str, rule: str, detail: str, score: float = 0.0) -> Finding:
    return Finding(ref, rule, "SATISFIED", detail, score=score)


def _losses_within(losses: list[dict[str, Any]], as_of: date, years: int) -> list[dict[str, Any]]:
    out = []
    for loss in losses:
        try:
            d = date.fromisoformat(str(loss.get("date"))[:10])
        except ValueError:
            out.append(loss)  # undated loss: count it (conservative)
            continue
        if (as_of - d).days <= 365 * years:
            out.append(loss)
    return out


# ---------------------------------------------------------------- universal (UW-GEN)
def _general(x: UWInputs) -> list[Finding]:
    f: list[Finding] = []
    if x.state not in rules.LICENSED_STATES:
        f.append(Finding("UW-GEN §2.1", "Risk must be located in an admitted state", "DECLINE",
                         f"{x.state} is not an admitted state", score=40))
    else:
        f.append(_sat("UW-GEN §2.1", "Risk must be located in an admitted state", f"{x.state} is admitted"))
    allowed = rules.LOB_STATE_RESTRICTIONS.get(x.lob)
    if allowed is not None and x.state not in allowed:
        f.append(Finding("UW-GEN §2.2", "Line-specific state availability", "DECLINE",
                         f"{x.lob} is not offered in {x.state}", score=40))
    if x.watchlist_matches:
        f.append(Finding("UW-GEN §4", "Applicant screened against the SIU watchlist", "REFER",
                         f"{x.watchlist_matches} watchlist match(es) on the applicant require confirmation", score=25))
    if x.nonpay_cancellation_24m:
        f.append(Finding("UW-GEN §4", "No prior policy cancelled for non-payment within 24 months", "DECLINE",
                         "a prior policy was cancelled for non-payment within 24 months", score=30))
    return f


# ---------------------------------------------------------------- personal auto (UW-PA)
def _personal_auto(r: PersonalAutoRisk, x: UWInputs) -> list[Finding]:
    f: list[Finding] = []
    if len(r.vehicles) > rules.PA_MAX_VEHICLES:
        f.append(Finding("UW-PA §1", "Maximum six vehicles per policy", "REFER", f"{len(r.vehicles)} vehicles", score=10))
    ages = [d.age for d in r.drivers]
    if any(a < rules.PA_MIN_DRIVER_AGE for a in ages):
        f.append(Finding("UW-PA §2.1", "Drivers aged 16-85 are eligible", "DECLINE", f"driver ages {ages}", score=30))
    elif any(a > rules.PA_MAX_DRIVER_AGE_AUTO_APPROVE for a in ages):
        f.append(Finding("UW-PA §2.1", "Drivers older than 85 are referred", "REFER", f"driver ages {ages}",
                         condition="Recent driving assessment for drivers over 85", score=12))
    else:
        youthful = sum(a < 21 for a in ages)
        f.append(_sat("UW-PA §2.1", "Drivers aged 16-85 are eligible", f"driver ages {ages}"
                      + (f"; {youthful} youthful driver(s) rated" if youthful else ""), score=6 * youthful))
    suspended = [d.name for d in r.drivers if d.license_suspended]
    if suspended:
        f.append(Finding("UW-PA §2.2", "Suspended drivers must be excluded or the risk declined", "DECLINE",
                         f"{len(suspended)} driver(s) with a suspended license", score=30))
    at_fault = max(d.at_fault_accidents_3y for d in r.drivers)
    if at_fault > rules.PA_MAX_AT_FAULT_ACCIDENTS_3Y:
        f.append(Finding("UW-PA §3.1", "Three or more at-fault accidents in 36 months is declined", "DECLINE",
                         f"{at_fault} at-fault accidents in 36 months", score=30))
    else:
        f.append(_sat("UW-PA §3.1", "Up to two at-fault accidents in 36 months, surcharged",
                      f"max {at_fault} at-fault accident(s) per driver", score=7 * at_fault))
    violations = max(d.violations_3y for d in r.drivers)
    if violations > rules.PA_MAX_VIOLATIONS_3Y:
        f.append(Finding("UW-PA §3.2", "More than three moving violations in 36 months is referred", "REFER",
                         f"{violations} violations in 36 months", score=15))
    else:
        f.append(_sat("UW-PA §3.2", "Up to three minor violations are acceptable", f"max {violations} violation(s)",
                      score=3 * violations))
    if any(d.dui_5y for d in r.drivers):
        f.append(Finding("UW-PA §3.3", "DUI/DWI or reckless driving within 5 years is declined", "DECLINE",
                         "major violation (DUI/DWI) within 5 years", score=35))
    if r.prior_insurance_lapse_days > rules.PA_MAX_LAPSE_DAYS_AUTO_APPROVE:
        f.append(Finding("UW-PA §3.4", "Coverage lapse over 30 days is referred", "REFER",
                         f"{r.prior_insurance_lapse_days}-day lapse in prior coverage",
                         condition="Proof of prior insurance; lapse surcharge applies", score=10))
    else:
        f.append(_sat("UW-PA §3.4", "Continuous prior insurance", f"{r.prior_insurance_lapse_days}-day lapse"))
    top = max(v.value for v in r.vehicles)
    if top > rules.PA_MAX_VEHICLE_VALUE_AUTO_APPROVE:
        f.append(Finding("UW-PA §4.1", "Vehicles valued above $150,000 are referred", "REFER",
                         f"highest vehicle value ${top:,.0f}", condition="Agreed-value endorsement review", score=8))
    else:
        f.append(_sat("UW-PA §4.1", "Vehicle value within auto-approval authority", f"highest vehicle value ${top:,.0f}"))
    if any(v.salvage_title for v in r.vehicles):
        f.append(Finding("UW-PA §4.2", "Salvage/rebuilt titles are liability-only", "CONDITION",
                         "salvage-title vehicle on the schedule",
                         condition="Physical damage excluded on salvage-title vehicles", score=5))
    if any(v.usage == "RIDESHARE" for v in r.vehicles):
        f.append(Finding("UW-PA §4.3", "Rideshare use requires the Rideshare Gap endorsement", "CONDITION",
                         "vehicle used for rideshare", condition="Rideshare Gap endorsement",
                         endorsement="PA-RIDESHARE-GAP", score=4))
    if x.credit_tier is CreditTier.POOR:
        f.append(_sat("UW-PA §5", "POOR credit is never a declination reason", "POOR credit tier (rating only)", score=8))
    return f


# ---------------------------------------------------------------- homeowners / renters / valuables (UW-HO)
def _homeowners(r: HomeownersRisk, x: UWInputs) -> list[Finding]:
    f: list[Finding] = []
    wildfire = int(x.external.get("wildfire_score", r.wildfire_score))
    if r.coverage_a_dwelling > rules.HO_MAX_COV_A_AUTO_APPROVE:
        f.append(Finding("UW-HO §2.1", "Coverage A above $1.5M is referred to High Value Homes", "REFER",
                         f"Coverage A ${r.coverage_a_dwelling:,.0f}", condition="Interior inspection", score=10))
    else:
        f.append(_sat("UW-HO §2.1", "Coverage A within auto-approval authority", f"Coverage A ${r.coverage_a_dwelling:,.0f}"))
    if r.roof_type == "WOOD_SHAKE" and wildfire >= rules.HO_WILDFIRE_REFER:
        f.append(Finding("UW-HO §3.1", "Wood shake roofs in wildfire score >= 60 areas are declined", "DECLINE",
                         f"wood shake roof, wildfire score {wildfire}", score=25))
    elif r.roof_type == "ASPHALT_SHINGLE" and r.roof_age_years > rules.HO_ROOF_AGE_DECLINE:
        f.append(Finding("UW-HO §3.1", "Asphalt shingle roofs older than 25 years are declined", "DECLINE",
                         f"{r.roof_age_years}-year-old asphalt roof", score=25))
    elif r.roof_age_years > rules.HO_ROOF_AGE_ACV_ENDORSEMENT:
        f.append(Finding("UW-HO §3.1", "Roofs older than 15 years take ACV roof settlement", "CONDITION",
                         f"{r.roof_age_years}-year-old roof", condition="ACV roof settlement endorsement",
                         endorsement="HO-ROOF-ACV", score=8))
    else:
        f.append(_sat("UW-HO §3.1", "Roof eligible for replacement cost settlement", f"{r.roof_age_years}-year-old roof"))
    age = x.as_of.year - r.year_built
    if age > rules.HO_DWELLING_AGE_UPDATES_REQUIRED and not (r.updated_electrical and r.updated_plumbing):
        f.append(Finding("UW-HO §3.2", "Homes over 50 years need updated electrical/plumbing/heating", "REFER",
                         f"{age}-year-old dwelling without full system updates", condition="Four-point inspection", score=12))
    if r.protection_class >= 9:
        f.append(Finding("UW-HO §3.3", "Protection class 9-10 is referred", "REFER", f"protection class {r.protection_class}",
                         condition="Monitored alarm required", score=10))
    if wildfire >= rules.HO_WILDFIRE_DECLINE:
        f.append(Finding("UW-HO §4.1", "Wildfire score >= 80 is out of appetite", "DECLINE", f"wildfire score {wildfire}",
                         score=35))
    elif wildfire >= rules.HO_WILDFIRE_REFER:
        f.append(Finding("UW-HO §4.1", "Wildfire score 60-79 is a conditional referral", "REFER", f"wildfire score {wildfire}",
                         condition="Defensible space (100 ft) verification and ember-resistant vents", score=18))
    else:
        f.append(_sat("UW-HO §4.1", "Wildfire score below 60 is in appetite", f"wildfire score {wildfire}",
                      score=wildfire * 0.15))
    if r.distance_to_coast_miles <= rules.HO_COASTAL_REFER_MILES and x.state in COASTAL_WIND_STATES:
        f.append(Finding("UW-HO §4.2", "Dwellings within 1 mile of the coast are referred", "REFER",
                         f"{r.distance_to_coast_miles} miles from the coast in {x.state}",
                         condition="Wind mitigation documentation; named-storm deductible >= 2% of Coverage A", score=12))
    flood = str(x.external.get("flood_zone", r.flood_zone))
    if flood in SPECIAL_FLOOD_ZONES:
        f.append(Finding("UW-HO §4.3", "Special flood hazard areas need a flood exclusion acknowledgement", "CONDITION",
                         f"flood zone {flood}", condition="Signed flood exclusion acknowledgement", score=6))
    losses = _losses_within(x.loss_history, x.as_of, 5)
    water = [loss for loss in losses if str(loss.get("cause", "")).upper() in WATER_CAUSES]
    if len(water) >= 2:
        f.append(Finding("UW-HO §5.1", "Two or more water losses in 5 years is declined", "DECLINE",
                         f"{len(water)} water losses in 5 years", score=25))
    elif len(losses) > rules.HO_MAX_LOSSES_5Y:
        f.append(Finding("UW-HO §5.1", "Three or more losses in 5 years is referred", "REFER", f"{len(losses)} losses in 5 years",
                         score=15))
    else:
        f.append(_sat("UW-HO §5.1", "Up to two losses in 5 years, surcharged", f"{len(losses)} loss(es) in 5 years",
                      score=6 * len(losses)))
    if r.vacancy_days > rules.HO_MAX_VACANCY_DAYS:
        f.append(Finding("UW-HO §5.2", "Dwellings vacant more than 60 days are declined", "DECLINE",
                         f"vacant {r.vacancy_days} days", score=25))
    elif r.occupancy == "SEASONAL":
        f.append(Finding("UW-HO §5.2", "Seasonal homes need alarm and low-temperature monitoring", "CONDITION",
                         "seasonal occupancy", condition="Central station alarm and low-temperature monitoring", score=5))
    dog = (r.dog_breed or "").upper()
    if dog in rules.HO_REFER_DOG_BREEDS:
        f.append(Finding("UW-HO §5.3", "Listed dog breeds are referred", "REFER", f"dog breed {dog.title()}", score=10))
    if r.trampoline:
        f.append(Finding("UW-HO §5.3", "Trampolines require safety netting", "CONDITION", "trampoline on premises",
                         condition="Trampoline safety netting confirmation", score=3))
    if r.swimming_pool:
        f.append(Finding("UW-HO §5.3", "Swimming pools must be fenced", "CONDITION", "swimming pool on premises",
                         condition="Pool fencing verification", score=3))
    if r.wood_stove:
        f.append(Finding("UW-HO §5.3", "Wood-burning stoves need a professional installation certificate", "CONDITION",
                         "wood-burning stove", condition="Professional wood stove installation certificate", score=3))
    return f


def _renters(r: RentersRisk, x: UWInputs) -> list[Finding]:
    f = []
    if r.coverage_c_personal_property > 100_000:
        f.append(Finding("UW-HO §6", "Renters personal property above $100,000 is referred", "REFER",
                         f"Coverage C ${r.coverage_c_personal_property:,.0f}", score=10))
    else:
        f.append(_sat("UW-HO §6", "Renters eligible in all admitted states", f"Coverage C ${r.coverage_c_personal_property:,.0f}"))
    if (r.dog_breed or "").upper() in rules.HO_REFER_DOG_BREEDS:
        f.append(Finding("UW-HO §5.3", "Listed dog breeds are referred", "REFER", f"dog breed {r.dog_breed}", score=10))
    return f


def _valuables(r: ValuableArticlesRisk, x: UWInputs) -> list[Finding]:
    f = []
    total = sum(i.appraised_value for i in r.items)
    top = max(i.appraised_value for i in r.items)
    if top > 100_000 or total > 500_000:
        f.append(Finding("UW-HO §7", "Single items over $100k or schedules over $500k are referred", "REFER",
                         f"largest item ${top:,.0f}, schedule ${total:,.0f}", score=12))
    stale = [i.description for i in r.items if i.appraised_value > 25_000 and i.appraisal_age_years > 5]
    if stale:
        f.append(Finding("UW-HO §7", "Items over $25k need an appraisal dated within 5 years", "CONDITION",
                         f"{len(stale)} item(s) with a stale appraisal", condition="Updated appraisal for items over $25,000",
                         score=4))
    jewelry = sum(i.appraised_value for i in r.items if i.category == "JEWELRY")
    if jewelry > 50_000 and not r.stored_in_safe:
        f.append(Finding("UW-HO §7", "Jewelry over $50k must be stored in a safe or vault", "CONDITION",
                         f"jewelry ${jewelry:,.0f} not stored in a safe", condition="Safe or vault storage", score=5))
    if not f:
        f.append(_sat("UW-HO §7", "Scheduled articles within authority", f"schedule ${total:,.0f}"))
    return f


def _umbrella(r: UmbrellaRisk, x: UWInputs) -> list[Finding]:
    f = []
    if r.underlying_auto_bi_per_occurrence < 500_000 or r.underlying_home_liability < 300_000:
        f.append(Finding("UW-PA §7", "Umbrella needs auto BI 250/500 and home liability $300k underlying", "CONDITION",
                         f"underlying auto BI ${r.underlying_auto_bi_per_occurrence:,} / home ${r.underlying_home_liability:,}",
                         condition="Raise underlying limits to the required minimums before binding", score=6))
    else:
        f.append(_sat("UW-PA §7", "Underlying limits meet umbrella requirements", "underlying limits adequate"))
    if r.youthful_drivers and r.requested_limit > 2_000_000:
        f.append(Finding("UW-PA §7", "Youthful drivers with umbrella limits above $2M are referred", "REFER",
                         f"{r.youthful_drivers} youthful driver(s), ${r.requested_limit:,} limit", score=12))
    return f


def _term_life(r: TermLifeRisk, x: UWInputs) -> list[Finding]:
    f = []
    if r.health_class == "TABLE_RATED" or r.hazardous_avocation:
        f.append(Finding("UW-GEN §6", "Table-rated health or hazardous avocations need underwriter judgment", "REFER",
                         f"health class {r.health_class}, hazardous avocation={r.hazardous_avocation}", score=15))
    else:
        f.append(_sat("UW-GEN §6", "Standard or better health class", f"health class {r.health_class}",
                      score=8 if r.tobacco_user else 0))
    return f


def _cyber(r: CyberRisk, x: UWInputs) -> list[Finding]:
    f = []
    if not r.mfa_enabled:
        if r.annual_revenue < 5_000_000:
            f.append(Finding("UW-CL §5.1", "Missing MFA is approved with conditions under $5M revenue", "CONDITION",
                             "MFA not enabled", condition="MFA on email and remote access within 60 days", score=8))
        else:
            f.append(Finding("UW-CL §5.1", "Missing MFA above $5M revenue is referred", "REFER", "MFA not enabled", score=15))
    else:
        f.append(_sat("UW-CL §5.1", "MFA and backups in place", f"MFA enabled, offline backups={r.offline_backups}"))
    if r.prior_incidents_3y >= 2:
        f.append(Finding("UW-CL §5.2", "Two or more incidents in 3 years is referred", "REFER",
                         f"{r.prior_incidents_3y} incidents in 3 years", score=15))
    if r.records_held > 1_000_000:
        f.append(Finding("UW-CL §5.3", "More than 1M PII records is referred", "REFER", f"{r.records_held:,} records", score=12))
    return f


def _class_appetite(klass: str) -> Finding:
    k = klass.upper()
    if k in rules.CL_OUT_OF_APPETITE_CLASSES:
        return Finding("UW-CL §2.3", "Out-of-appetite commercial classes are declined", "DECLINE",
                       f"business class {k} is out of appetite", score=45)
    if k in rules.CL_REFER_CLASSES:
        return Finding("UW-CL §2.2", "Refer classes need underwriter review", "REFER", f"business class {k} is a refer class",
                       score=15)
    if k in rules.CL_IN_APPETITE_CLASSES:
        return _sat("UW-CL §2.1", "In-appetite commercial class", f"business class {k}")
    return Finding("UW-CL §2.2", "Unlisted classes need underwriter review", "REFER", f"business class {k} is not listed",
                   score=12)


def _commercial_auto(r: CommercialAutoRisk, x: UWInputs) -> list[Finding]:
    f = [_class_appetite(r.business_class)]
    n = len(r.vehicles)
    if n > rules.CL_AUTO_MAX_FLEET:
        f.append(Finding("UW-CL §4.1", "Fleets over 50 units go to National Accounts", "REFER", f"{n} power units", score=10))
    else:
        f.append(_sat("UW-CL §4.1", "Fleet of 1-50 units", f"{n} power units"))
    if r.radius_miles > rules.CL_AUTO_REFER_RADIUS:
        f.append(Finding("UW-CL §4.2", "Radius above 500 miles is referred", "REFER", f"{r.radius_miles}-mile radius", score=10))
    if r.hazmat:
        f.append(Finding("UW-CL §4.3", "Placarded hazmat hauling is declined", "DECLINE", "hazardous materials hauled", score=40))
    ratio = r.drivers_with_major_violations / max(r.drivers_count, 1)
    if ratio > 0.40:
        f.append(Finding("UW-CL §4.4", "Over 40% of drivers with major violations is declined", "DECLINE",
                         f"{ratio:.0%} of drivers with a major violation", score=30))
    elif ratio > 0.20:
        f.append(Finding("UW-CL §4.4", "Over 20% of drivers with major violations is referred", "REFER",
                         f"{ratio:.0%} of drivers with a major violation", score=15))
    else:
        f.append(_sat("UW-CL §4.4", "Driver quality acceptable", f"{ratio:.0%} of drivers with a major violation",
                      score=ratio * 30))
    return f


def _commercial_property(r: CommercialPropertyRisk, x: UWInputs) -> list[Finding]:
    f = [_class_appetite(r.business_class)]
    if r.business_class.upper() == "RESTAURANT" and r.cooking_with_hood_suppression is False:
        f.append(Finding("UW-CL §2.2", "Restaurants need UL-300 hood suppression", "REFER", "no hood suppression", score=10))
    if r.years_in_business < 3:
        f.append(_sat("UW-CL §2.4", "Under 3 years of experience is surcharged", f"{r.years_in_business} years in business",
                      score=5))
    tiv = r.total_insured_value
    if tiv > rules.CL_MAX_TIV_AUTO_APPROVE:
        f.append(Finding("UW-CL §3.2", "TIV above $10M goes to the Large Property desk", "REFER", f"TIV ${tiv:,.0f}", score=12))
    elif tiv > rules.CL_SPRINKLER_REQUIRED_TIV and not r.sprinklered:
        f.append(Finding("UW-CL §3.1", "TIV above $5M must be sprinklered", "REFER", f"unsprinklered, TIV ${tiv:,.0f}", score=12))
    else:
        f.append(_sat("UW-CL §3.2", "TIV within authority", f"TIV ${tiv:,.0f}"))
    if r.protection_class >= 9:
        f.append(Finding("UW-CL §3.3", "Protection class 9-10 is referred", "REFER", f"protection class {r.protection_class}",
                         score=10))
    wildfire = int(x.external.get("wildfire_score", r.wildfire_score))
    if wildfire >= 80:
        f.append(Finding("UW-CL §3.4", "Wildfire score >= 80 is declined", "DECLINE", f"wildfire score {wildfire}", score=35))
    elif wildfire >= 60:
        f.append(Finding("UW-CL §3.4", "Wildfire score 60-79 is referred", "REFER", f"wildfire score {wildfire}", score=15))
    flood = str(x.external.get("flood_zone", r.flood_zone))
    if flood in ("V", "VE"):
        f.append(Finding("UW-CL §3.4", "Coastal flood zones V/VE are referred with flood excluded", "REFER",
                         f"flood zone {flood}", condition="Flood excluded", score=12))
    if r.lob == "BUSINESS_OWNERS" and (r.annual_revenue > 10_000_000 or r.employees > 100):
        f.append(Finding("UW-CL §3.5", "BOP limited to $10M revenue and 100 employees", "REFER",
                         f"revenue ${r.annual_revenue:,.0f}, {r.employees} employees",
                         condition="Move to Commercial Property + General Liability", score=8))
    return f


# ---------------------------------------------------------------- entry point
def evaluate(x: UWInputs) -> UWEvaluation:
    risk = validate_risk_details(x.lob, x.risk_details)
    findings = _general(x)
    match risk:
        case PersonalAutoRisk():
            findings += _personal_auto(risk, x)
        case HomeownersRisk():
            findings += _homeowners(risk, x)
        case RentersRisk():
            findings += _renters(risk, x)
        case ValuableArticlesRisk():
            findings += _valuables(risk, x)
        case UmbrellaRisk():
            findings += _umbrella(risk, x)
        case TermLifeRisk():
            findings += _term_life(risk, x)
        case CyberRisk():
            findings += _cyber(risk, x)
        case CommercialAutoRisk():
            findings += _commercial_auto(risk, x)
        case CommercialPropertyRisk():
            findings += _commercial_property(risk, x)

    worst = max((SEVERITY[f.outcome] for f in findings), default=0)
    recommendation, fit = {
        3: (UWDecisionType.DECLINE, AppetiteFit.OUT_OF_APPETITE),
        2: (UWDecisionType.REFER, AppetiteFit.CONDITIONAL_REFER),
        1: (UWDecisionType.APPROVE_WITH_CONDITIONS, AppetiteFit.IN_APPETITE),
        0: (UWDecisionType.APPROVE, AppetiteFit.IN_APPETITE),
    }[worst]

    credit = {CreditTier.EXCELLENT: -4, CreditTier.GOOD: 0, CreditTier.FAIR: 4, CreditTier.POOR: 8}[x.credit_tier]
    score = max(0.0, min(100.0, 15 + credit + sum(f.score for f in findings)))

    gaps = []
    if x.lob in (L.HOMEOWNERS, L.COMMERCIAL_PROPERTY, L.BUSINESS_OWNERS) and "wildfire_score" not in x.external:
        gaps.append("wildfire_score missing from the hazard feed (used the application value)")
    if x.lob is L.PERSONAL_AUTO and "mvr_points" not in x.external:
        gaps.append("MVR not returned by the data feed (used the application driver history)")

    return UWEvaluation(
        recommendation=recommendation, appetite_fit=fit, risk_score=round(score, 1), findings=findings,
        conditions=list(dict.fromkeys(f.condition for f in findings if f.condition and f.outcome in ("CONDITION",))),
        required_endorsements=list(dict.fromkeys(f.endorsement for f in findings if f.endorsement)),
        min_deductibles=dict(MIN_DEDUCTIBLES.get(x.lob, {})), data_gaps=gaps,
    )


def uw_risk_tier(pricing_tier: RiskTier | None, risk_score: float, adverse: bool) -> RiskTier:
    """Rating tier from the rating engine, forced to NON_STANDARD when the risk needs referral or declination."""
    if adverse or risk_score >= 60:
        return RiskTier.NON_STANDARD
    if pricing_tier is not None:
        return pricing_tier
    return RiskTier.PREFERRED if risk_score < 30 else RiskTier.STANDARD
