"""Household protection-gap and cross-sell rules (Agent 4, PC-CAT §4).

Gaps are derived from the household's life events and in-force coverage; each maps to product
recommendations priced with the real rating engine on an *indicative* risk profile (assumptions are
returned so a producer can confirm them before quoting).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.core import rules
from app.core.catalog import get_product
from app.core.pricing import DiscountContext, PricingRequest, rate
from app.schemas.enums import CreditTier, LifeEventType, LineOfBusiness, PackageTier, PaymentPlan, Priority

L = LineOfBusiness
E = LifeEventType
RECENT_EVENT_DAYS = 365
HOT_EVENT_DAYS = 45
UMBRELLA_AUTO_BI_MIN = 250   # UW-PA §7 / PC-CAT §4.2 (per-person thousands of the 250/500 split)
UMBRELLA_HOME_LIABILITY_MIN = 300_000
LIFE_INCOME_MULTIPLE = 10    # PC-CAT §4.1 new child: 10-12x income


@dataclass
class InForceLine:
    line_of_business: LineOfBusiness
    policy_number: str
    total_premium: float
    coverages: list[dict[str, Any]]
    insured_risks: dict[str, Any]
    discounts: list[str]


@dataclass
class Household:
    customer_id: str
    state: str
    zip_code: str
    city: str
    homeowner: bool
    marital_status: str | None
    dependents: int
    household_size: int
    annual_income: float | None
    age: int | None
    credit_tier: CreditTier
    tenure_years: float
    engagement_score: float
    lines: list[InForceLine]
    life_events: list[dict[str, Any]]           # [{"type", "date", "source"}]
    as_of: date
    interaction_text: str = ""

    def has(self, lob: LineOfBusiness) -> bool:
        return any(x.line_of_business is lob for x in self.lines)

    def line(self, lob: LineOfBusiness) -> InForceLine | None:
        return next((x for x in self.lines if x.line_of_business is lob), None)

    def recent_events(self, days: int = RECENT_EVENT_DAYS) -> dict[LifeEventType, date]:
        out: dict[LifeEventType, date] = {}
        for ev in self.life_events:
            try:
                t, d = E(ev["type"]), date.fromisoformat(str(ev.get("date") or self.as_of))
            except (KeyError, ValueError):
                continue
            if (self.as_of - d).days <= days and (t not in out or d > out[t]):
                out[t] = d
        return out


@dataclass
class Gap:
    code: str
    gap: str
    current_state: str
    risk_explanation: str
    severity: str
    lines: list[LineOfBusiness]
    citation: str
    trigger: LifeEventType | None = None


@dataclass
class Recommendation:
    line_of_business: LineOfBusiness
    product_code: str
    rationale: str
    estimated_annual_premium: float
    bundle_savings: float
    citation: str
    assumptions: dict[str, Any] = field(default_factory=dict)
    gap_code: str = ""
    upsell: bool = False


def _auto_bi(line: InForceLine | None) -> int | None:
    if line is None:
        return None
    lim = next((c.get("limit") for c in line.coverages if c.get("code") == "BI"), None)
    m = re.match(r"(\d+)/", str(lim or ""))
    return int(m.group(1)) if m else None


def _home_liability(h: Household) -> int | None:
    for lob in (L.HOMEOWNERS, L.RENTERS):
        ln = h.line(lob)
        if ln:
            lim = next((c.get("limit") for c in ln.coverages if c.get("code") == "COV_E"), None)
            if lim and str(lim).replace(",", "").isdigit():
                return int(str(lim).replace(",", ""))
    return None


def detect_gaps(h: Household, extra_events: list[LifeEventType] | None = None) -> list[Gap]:
    ev = h.recent_events()
    for e in extra_events or []:
        ev.setdefault(e, h.as_of)
    gaps: list[Gap] = []
    auto = h.line(L.PERSONAL_AUTO)
    teen = any(d.get("age", 99) < 21 for d in (auto.insured_risks.get("drivers", []) if auto else []))
    pool = any(x.insured_risks.get("swimming_pool") for x in h.lines)
    if (E.NEW_HOME in ev or h.homeowner) and not h.has(L.HOMEOWNERS):
        renters = h.has(L.RENTERS)
        gaps.append(Gap("DWELLING_UNINSURED", "Home is not insured",
                        "Renters (HO-4) policy covers belongings only" if renters else "No property policy on file",
                        "A renters policy never covers the structure; a fire or storm loss to the new home would be "
                        "uninsured and the mortgage lender requires dwelling coverage at closing.",
                        "HIGH", [L.HOMEOWNERS], "PC-CAT §4.1", E.NEW_HOME if E.NEW_HOME in ev else None))
    if (E.NEW_CHILD in ev or h.dependents > 0 or E.MARRIAGE in ev) and not h.has(L.TERM_LIFE):
        sev = "HIGH" if E.NEW_CHILD in ev or h.dependents > 0 else "MEDIUM"
        income = f"${h.annual_income:,.0f}" if h.annual_income else "household"
        gaps.append(Gap("NO_LIFE_COVERAGE", "No life insurance for a household with dependents",
                        "No term life policy on file",
                        f"Losing the {income} income would leave the family without support; PC-CAT guides "
                        f"{LIFE_INCOME_MULTIPLE}-12x income of term coverage.", sev, [L.TERM_LIFE], "PC-CAT §4.1",
                        E.NEW_CHILD if E.NEW_CHILD in ev else E.MARRIAGE if E.MARRIAGE in ev else None))
    wants_umbrella = (E.NEW_HOME in ev or E.NEW_CHILD in ev or E.TEEN_DRIVER in ev or teen or pool
                      or (h.annual_income or 0) >= 150_000 or (h.homeowner and h.dependents > 0))
    if wants_umbrella and not h.has(L.UMBRELLA) and (auto or h.homeowner or h.has(L.HOMEOWNERS)):
        why = [w for w, cond in (("a teen driver", teen or E.TEEN_DRIVER in ev), ("a pool", pool),
                                  ("new home equity to protect", E.NEW_HOME in ev),
                                  ("a growing family", E.NEW_CHILD in ev or h.dependents > 0)) if cond]
        gaps.append(Gap("LIABILITY_EXPOSURE", "Liability limits below household exposure",
                        f"Auto BI {_auto_bi(auto) or 'n/a'}K per person; home liability "
                        f"${_home_liability(h) or 0:,.0f}; no umbrella",
                        "A serious at-fault injury judgment can exceed the underlying limits and reach savings, home "
                        "equity and future wages" + (f" ({', '.join(why)})" if why else "") + ".",
                        "MEDIUM", [L.UMBRELLA], "PC-CAT §4.2", E.TEEN_DRIVER if teen else None))
    if auto and (E.NEW_VEHICLE in ev):
        has_gap = any(c.get("code") == "GAP" for c in auto.coverages)
        financed = any(v.get("lienholder") for v in auto.insured_risks.get("vehicles", []))
        if financed and not has_gap:
            gaps.append(Gap("NO_GAP_COVERAGE", "Financed vehicle without loan/lease gap coverage",
                            "Policy pays actual cash value only", "After a total loss the loan balance can exceed the "
                            "car's ACV; the difference is owed out of pocket.", "MEDIUM", [L.PERSONAL_AUTO],
                            "PC-CAT §4.1", E.NEW_VEHICLE))
    if E.MARRIAGE in ev or re.search(r"\bjewel|\bengagement ring|\bwedding ring|\bwatch collection|\bfine art", h.interaction_text, re.I):
        if not h.has(L.VALUABLE_ARTICLES):
            gaps.append(Gap("VALUABLES_SUBLIMIT", "Jewelry and valuables above the home-policy special limits",
                            "Theft of jewelry is capped by the HO special limit", "Rings, watches and art above the "
                            "special limit are only partially covered and never for mysterious disappearance.",
                            "LOW", [L.VALUABLE_ARTICLES], "PC-CAT §4.3", E.MARRIAGE if E.MARRIAGE in ev else None))
    if E.NEW_BUSINESS in ev and not (h.has(L.BUSINESS_OWNERS) or h.has(L.CYBER)):
        gaps.append(Gap("BUSINESS_PURSUITS_EXCLUDED", "Business activity is excluded from personal policies",
                        "Personal auto/home exclude business pursuits", "Customer injuries, business property and data "
                        "breaches from the new business are not covered by personal policies.", "HIGH",
                        [L.BUSINESS_OWNERS, L.CYBER], "PC-CAT §4.1", E.NEW_BUSINESS))
    if E.RELOCATION in ev and E.NEW_HOME not in ev:
        gaps.append(Gap("RELOCATION_RERATE", "Policies rated for the previous location",
                        "Garaging / residence address may be outdated", "Coverage and price depend on territory; an "
                        "outdated address can lead to a claim dispute.", "LOW", [L.PERSONAL_AUTO], "PC-CAT §4.1",
                        E.RELOCATION))
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    return sorted(gaps, key=lambda g: order[g.severity])


# ----------------------------------------------------------------------------- indicative pricing
def _indicative_risk(lob: LineOfBusiness, h: Household) -> tuple[dict[str, Any], dict[str, Any]]:
    """(risk_details, assumptions shown to the producer)."""
    auto = h.line(L.PERSONAL_AUTO)
    if lob is L.HOMEOWNERS:
        cov_a = float(min(900_000, max(250_000, round((h.annual_income or 90_000) * 3 / 10_000) * 10_000)))
        risk = {"lob": "HOMEOWNERS", "property_address": f"{h.city}, {h.state} {h.zip_code}",
                "year_built": h.as_of.year - 20, "construction": "FRAME", "square_feet": 2000, "stories": 2,
                "roof_type": "ASPHALT_SHINGLE", "roof_age_years": 8, "protection_class": 5, "coverage_a_dwelling": cov_a,
                "distance_to_coast_miles": 50.0, "flood_zone": "X", "wildfire_score": 20}
        return risk, {"coverage_a_dwelling": cov_a, "year_built": risk["year_built"], "construction": "FRAME",
                      "note": "confirm dwelling replacement cost, year built and roof age from the closing documents"}
    if lob is L.TERM_LIFE:
        face = float(max(250_000, round((h.annual_income or 75_000) * LIFE_INCOME_MULTIPLE / 50_000) * 50_000))
        risk = {"lob": "TERM_LIFE", "insured_age": min(max(h.age or 40, 18), 80), "face_amount": face, "term_years": 20,
                "tobacco_user": False, "health_class": "PREFERRED"}
        return risk, {"face_amount": face, "term_years": 20, "health_class": "PREFERRED (pending underwriting)"}
    if lob is L.UMBRELLA:
        vehicles = len(auto.insured_risks.get("vehicles", [])) if auto else 0
        youth = sum(1 for d in (auto.insured_risks.get("drivers", []) if auto else []) if d.get("age", 99) < 25)
        risk = {"lob": "UMBRELLA", "requested_limit": 1_000_000, "underlying_auto_bi_per_occurrence": 500_000,
                "underlying_home_liability": UMBRELLA_HOME_LIABILITY_MIN, "vehicles_count": vehicles,
                "youthful_drivers": youth, "properties_count": 1}
        return risk, {"requested_limit": 1_000_000, "requires": "auto BI 250/500 and home liability $300,000 (PC-CAT §4.2)"}
    if lob is L.VALUABLE_ARTICLES:
        risk = {"lob": "VALUABLE_ARTICLES", "items": [{"category": "JEWELRY", "description": "Engagement and wedding rings",
                                                       "appraised_value": 8000.0}]}
        return risk, {"scheduled_items": "rings appraised at $8,000 (confirm appraisal)"}
    return {}, {"note": "indicative minimum premium; full underwriting submission required"}


def estimate_premium(lob: LineOfBusiness, h: Household, multi_policy: bool) -> tuple[float, dict[str, Any]]:
    risk, assumptions = _indicative_risk(lob, h)
    if not risk:
        return get_product(lob).min_premium, assumptions
    req = PricingRequest(line_of_business=lob, state=h.state, zip_code=h.zip_code, risk_details=risk,
                         package_tier=PackageTier.RECOMMENDED, payment_plan=PaymentPlan.ANNUAL, credit_tier=h.credit_tier,
                         discount_context=DiscountContext(multi_policy=multi_policy and lob in rules.MULTI_POLICY_ELIGIBLE,
                                                          loyalty_years=int(h.tenure_years)))
    return rate(req, h.as_of.year).total_premium, assumptions


def recommend(h: Household, gaps: list[Gap]) -> list[Recommendation]:
    recs: list[Recommendation] = []
    seen: set[LineOfBusiness] = set()
    auto = h.line(L.PERSONAL_AUTO)
    for g in gaps:
        for lob in g.lines:
            if lob in seen:
                continue
            seen.add(lob)
            if g.code == "NO_GAP_COVERAGE":  # upsell on the existing auto policy, not a new line
                recs.append(Recommendation(L.PERSONAL_AUTO, get_product(L.PERSONAL_AUTO).product_code,
                                           "Move the auto policy to the Premier package for Loan/Lease Gap and New Car "
                                           "Replacement on the financed vehicle.", 95.0, 0.0, g.citation,
                                           {"coverages": ["GAP", "NEWCAR"]}, g.code, upsell=True))
                continue
            if g.code == "RELOCATION_RERATE":
                continue  # handled as a servicing endorsement, not a sale
            eligible = lob in rules.MULTI_POLICY_ELIGIBLE
            gross, _ = estimate_premium(lob, h, multi_policy=False)
            net, assumptions = estimate_premium(lob, h, multi_policy=eligible and bool(h.lines))
            savings = round(gross - net, 2)
            # adding a second eligible line also unlocks the discount on in-force lines that lack it
            for ln in h.lines:
                if eligible and ln.line_of_business in rules.MULTI_POLICY_ELIGIBLE and "MULTI_POLICY" not in ln.discounts:
                    savings += round(ln.total_premium * rules.DISCOUNTS["MULTI_POLICY"], 2)
            product = get_product(lob)
            rationale = {
                "DWELLING_UNINSURED": f"{product.name} for the new home (replaces the renters policy at closing); include "
                                      "Water Backup and Service Line (PC-CAT §4.1).",
                "NO_LIFE_COVERAGE": f"{product.name}: {assumptions.get('face_amount', 0):,.0f} face amount, 20-year level term "
                                    f"(~{LIFE_INCOME_MULTIPLE}x income) to protect the family.",
                "LIABILITY_EXPOSURE": f"{product.name} $1M excess liability over auto and home.",
                "VALUABLES_SUBLIMIT": f"{product.name} scheduling rings/valuables at agreed value, no deductible.",
                "BUSINESS_PURSUITS_EXCLUDED": f"{product.name} for the new business.",
            }.get(g.code, f"{product.name} to close the {g.gap.lower()} gap.")
            recs.append(Recommendation(lob, product.product_code, rationale, round(net, 2), round(savings, 2),
                                       g.citation, assumptions, g.code))
            if g.code == "LIABILITY_EXPOSURE" and (_auto_bi(auto) or 0) < UMBRELLA_AUTO_BI_MIN and auto:
                recs.append(Recommendation(L.PERSONAL_AUTO, get_product(L.PERSONAL_AUTO).product_code,
                                           f"Raise auto liability from {_auto_bi(auto)}K to 250/500 - required underlying "
                                           "limit for the umbrella (PC-CAT §4.2).", round(auto.total_premium * 0.12, 2), 0.0,
                                           "PC-CAT §4.2", {"from_bi": _auto_bi(auto), "to_bi": "250/500"}, g.code, upsell=True))
    return recs


def bundles(h: Household, recs: list[Recommendation]) -> list[dict[str, Any]]:
    """Up to three bundles: core (top HIGH gap), core + protection, full household."""
    new = [r for r in recs if not r.upsell]
    if not new:
        return []
    kept = [x for x in h.lines if not (x.line_of_business is L.RENTERS and any(r.line_of_business is L.HOMEOWNERS for r in new))]
    base_lines = [x.line_of_business for x in kept]
    base_prem = sum(x.total_premium for x in kept)
    out = []
    for n, name in ((1, "Essentials"), (2, "Family Protection"), (len(new), "Complete Household")):
        pick = new[:n]
        key = tuple(r.line_of_business for r in pick)
        if any(tuple(b["_key"]) == key for b in out):
            continue
        lines = list(dict.fromkeys(base_lines + [r.line_of_business for r in pick]))
        label = " + ".join(get_product(x).name.split(" (")[0] for x in lines)
        out.append({"_key": key, "bundle_name": f"{name}: {label}", "lines": lines,
                    "estimated_total_premium": round(base_prem + sum(r.estimated_annual_premium for r in pick), 2),
                    "estimated_savings": round(sum(r.bundle_savings for r in pick), 2)})
    for b in out:
        b.pop("_key")
    return out


def propensity(h: Household, gaps: list[Gap]) -> float:
    ev = h.recent_events()
    p = 0.2
    if any((h.as_of - d).days <= HOT_EVENT_DAYS for d in ev.values()):
        p += 0.2
    if any(g.severity == "HIGH" for g in gaps):
        p += 0.15
    p += 0.15 * min(max(h.engagement_score, 0), 100) / 100
    if len(h.lines) >= 2:
        p += 0.1
    if h.tenure_years >= 3:
        p += 0.05
    if (h.annual_income or 0) >= 100_000:
        p += 0.05
    return round(min(0.95, max(0.05, p)), 3)


def priority(h: Household, gaps: list[Gap]) -> Priority:
    ev = h.recent_events()
    hot = any(g.severity == "HIGH" and g.trigger and g.trigger in ev and (h.as_of - ev[g.trigger]).days <= HOT_EVENT_DAYS
              for g in gaps)
    if hot:
        return Priority.URGENT
    if any(g.severity == "HIGH" for g in gaps):
        return Priority.HIGH
    if gaps:
        return Priority.NORMAL
    return Priority.LOW


def merge_life_events(existing: list[dict[str, Any]], new: list[LifeEventType], when: date, source: str) -> list[dict[str, Any]]:
    """Append newly detected events, skipping ones already recorded within 90 days (idempotent re-detection)."""
    out = list(existing or [])
    for e in new:
        dup = any(x.get("type") == e.value and abs((date.fromisoformat(str(x.get("date", when))) - when).days) <= 90
                  for x in out)
        if not dup:
            out.append({"type": e.value, "date": when.isoformat(), "source": source})
    return out


def within_days(d: date, as_of: date, days: int) -> bool:
    return as_of - timedelta(days=days) <= d <= as_of
