"""Product catalog (source of truth for products table, pricing engine and PC-CAT knowledge doc)."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.core.rules import LICENSED_STATES, LOB_STATE_RESTRICTIONS
from app.schemas.enums import LineOfBusiness as L
from app.schemas.enums import PackageTier as T


@dataclass(frozen=True)
class CoverageDef:
    code: str
    name: str
    base_rate: float                         # premium per exposure unit (see pricing._exposure)
    limits: dict[T, str | None]              # per-tier limit label; None => not included in tier
    deductibles: dict[T, float] = field(default_factory=dict)
    limit_factors: dict[T, float] = field(default_factory=lambda: {T.BASIC: 0.82, T.RECOMMENDED: 1.0, T.PREMIER: 1.22})

    def included(self, tier: T) -> bool:
        return self.limits.get(tier) is not None


@dataclass(frozen=True)
class ProductDef:
    product_code: str
    lob: L
    name: str
    description: str
    is_commercial: bool
    min_premium: float
    coverages: tuple[CoverageDef, ...]
    bundle_partners: tuple[L, ...] = ()
    target_segments: tuple[str, ...] = ()
    kb_reference: str = ""

    @property
    def eligible_states(self) -> tuple[str, ...]:
        return LOB_STATE_RESTRICTIONS.get(self.lob, LICENSED_STATES)


ALL = (T.BASIC, T.RECOMMENDED, T.PREMIER)
FLAT = {t: 1.0 for t in ALL}


def _tiers(basic: str | None, rec: str | None, prem: str | None) -> dict[T, str | None]:
    return {T.BASIC: basic, T.RECOMMENDED: rec, T.PREMIER: prem}


def _ded(basic: float, rec: float, prem: float) -> dict[T, float]:
    return {T.BASIC: basic, T.RECOMMENDED: rec, T.PREMIER: prem}


PRODUCTS: dict[L, ProductDef] = {
    L.PERSONAL_AUTO: ProductDef(
        "PA-100", L.PERSONAL_AUTO, "Personal Auto",
        "Private passenger auto policy with liability, uninsured motorist, medical and physical damage coverages.",
        False, 450.0,
        (
            CoverageDef("BI", "Bodily Injury Liability", 310.0, _tiers("30/60", "100/300", "250/500")),
            CoverageDef("PD", "Property Damage Liability", 190.0, _tiers("25,000", "100,000", "250,000")),
            CoverageDef("UM", "Uninsured/Underinsured Motorist", 72.0, _tiers("30/60", "100/300", "250/500")),
            CoverageDef("MED", "Medical Payments / PIP", 48.0, _tiers("2,500", "5,000", "10,000")),
            CoverageDef("COLL", "Collision", 330.0, _tiers("ACV", "ACV", "ACV"), _ded(1000, 500, 500), FLAT),
            CoverageDef("COMP", "Comprehensive", 120.0, _tiers("ACV", "ACV", "ACV"), _ded(1000, 500, 250), FLAT),
            CoverageDef("RENT", "Rental Reimbursement", 32.0, _tiers(None, "40/day 30 days", "60/day 30 days"), limit_factors=FLAT),
            CoverageDef("ROAD", "Roadside Assistance", 18.0, _tiers(None, "Included", "Included"), limit_factors=FLAT),
            CoverageDef("GAP", "Loan/Lease Gap", 40.0, _tiers(None, None, "25% of ACV"), limit_factors=FLAT),
            CoverageDef("NEWCAR", "New Car Replacement", 55.0, _tiers(None, None, "Included"), limit_factors=FLAT),
        ),
        (L.HOMEOWNERS, L.RENTERS, L.UMBRELLA),
        ("FAMILIES", "COMMUTERS", "YOUNG_PROFESSIONALS"),
        "PW-PA",
    ),
    L.HOMEOWNERS: ProductDef(
        "HO-300", L.HOMEOWNERS, "Homeowners (HO-3)",
        "Special-form dwelling coverage with named-peril contents, loss of use and personal liability.",
        False, 600.0,
        (
            CoverageDef("COV_A", "Coverage A - Dwelling", 3.05, _tiers("Replacement Cost", "Replacement Cost", "Extended RC 125%"), _ded(2500, 1000, 1000)),
            CoverageDef("COV_B", "Coverage B - Other Structures", 0.30, _tiers("10% of A", "10% of A", "20% of A"), limit_factors=_ded(1.0, 1.0, 2.0)),
            CoverageDef("COV_C", "Coverage C - Personal Property", 0.55, _tiers("50% of A (ACV)", "70% of A (RC)", "75% of A (RC)"), limit_factors=_ded(0.75, 1.0, 1.1)),
            CoverageDef("COV_D", "Coverage D - Loss of Use", 0.18, _tiers("20% of A", "30% of A", "40% of A"), limit_factors=_ded(0.8, 1.0, 1.2)),
            CoverageDef("COV_E", "Coverage E - Personal Liability", 85.0, _tiers("100,000", "300,000", "500,000")),
            CoverageDef("COV_F", "Coverage F - Medical Payments", 14.0, _tiers("1,000", "5,000", "10,000")),
            CoverageDef("WBU", "Water Backup & Sump Overflow", 70.0, _tiers(None, "10,000", "25,000"), limit_factors=_ded(1.0, 1.0, 1.5)),
            CoverageDef("ORD", "Ordinance or Law", 45.0, _tiers(None, "10% of A", "25% of A"), limit_factors=_ded(1.0, 1.0, 1.6)),
            CoverageDef("EQB", "Equipment Breakdown", 40.0, _tiers(None, None, "100,000"), limit_factors=FLAT),
            CoverageDef("SVC", "Service Line", 28.0, _tiers(None, None, "10,000"), limit_factors=FLAT),
        ),
        (L.PERSONAL_AUTO, L.UMBRELLA, L.VALUABLE_ARTICLES),
        ("HOMEOWNERS", "FAMILIES"),
        "PW-HO",
    ),
    L.RENTERS: ProductDef(
        "HO-400", L.RENTERS, "Renters (HO-4)",
        "Contents and liability coverage for tenants.",
        False, 120.0,
        (
            CoverageDef("COV_C", "Coverage C - Personal Property", 4.1, _tiers("ACV", "Replacement Cost", "Replacement Cost"), _ded(1000, 500, 250)),
            CoverageDef("COV_D", "Coverage D - Loss of Use", 12.0, _tiers("20% of C", "30% of C", "40% of C")),
            CoverageDef("COV_E", "Coverage E - Personal Liability", 38.0, _tiers("100,000", "300,000", "500,000")),
            CoverageDef("COV_F", "Coverage F - Medical Payments", 8.0, _tiers("1,000", "2,500", "5,000")),
            CoverageDef("IDT", "Identity Theft Expense", 22.0, _tiers(None, "15,000", "25,000"), limit_factors=FLAT),
        ),
        (L.PERSONAL_AUTO, L.UMBRELLA),
        ("RENTERS", "YOUNG_PROFESSIONALS", "STUDENTS"),
        "PW-HO",
    ),
    L.UMBRELLA: ProductDef(
        "UMB-100", L.UMBRELLA, "Personal Umbrella",
        "Excess liability over auto and home policies; requires minimum underlying limits.",
        False, 180.0,
        (CoverageDef("UMB", "Excess Personal Liability", 215.0, _tiers("1,000,000", "2,000,000", "5,000,000"), limit_factors=_ded(1.0, 1.7, 3.2)),),
        (L.PERSONAL_AUTO, L.HOMEOWNERS),
        ("HIGH_NET_WORTH", "FAMILIES", "LANDLORDS"),
        "PW-SP",
    ),
    L.TERM_LIFE: ProductDef(
        "TL-200", L.TERM_LIFE, "Term Life",
        "Level-premium term life insurance, 10/15/20/30-year terms.",
        False, 150.0,
        (
            CoverageDef("DB", "Death Benefit", 0.60, _tiers("Face Amount", "Face Amount", "Face Amount"), limit_factors=FLAT),
            CoverageDef("WOP", "Waiver of Premium Rider", 0.0, _tiers(None, "Included", "Included"), limit_factors=FLAT),
            CoverageDef("ADB", "Accelerated Death Benefit", 0.0, _tiers("Included", "Included", "Included"), limit_factors=FLAT),
            CoverageDef("CHILD", "Child Term Rider", 60.0, _tiers(None, None, "10,000"), limit_factors=FLAT),
        ),
        (),
        ("FAMILIES", "NEW_PARENTS", "MORTGAGE_HOLDERS"),
        "PW-SP",
    ),
    L.VALUABLE_ARTICLES: ProductDef(
        "VA-100", L.VALUABLE_ARTICLES, "Valuable Articles Floater",
        "Scheduled, agreed-value all-risk coverage for jewelry, art, watches and collectibles. No deductible.",
        False, 75.0,
        (CoverageDef("SCHED", "Scheduled Articles", 1.0, _tiers("Agreed Value", "Agreed Value", "Agreed Value + 25% newly acquired"), _ded(250, 0, 0), _ded(0.95, 1.0, 1.08)),),
        (L.HOMEOWNERS, L.RENTERS),
        ("HIGH_NET_WORTH", "NEWLYWEDS"),
        "PW-SP",
    ),
    L.CYBER: ProductDef(
        "CY-100", L.CYBER, "Cyber Protection",
        "Household or small-business cyber: breach response, cyber extortion, funds transfer fraud, liability.",
        False, 99.0,
        (
            CoverageDef("BREACH", "Breach Response & Notification", 1.0, _tiers("50,000", "250,000", "1,000,000"), _ded(2500, 1000, 1000), _ded(0.7, 1.0, 1.6)),
            CoverageDef("EXTORT", "Cyber Extortion / Ransomware", 0.45, _tiers(None, "100,000", "500,000"), limit_factors=_ded(1.0, 1.0, 1.7)),
            CoverageDef("FTF", "Funds Transfer Fraud", 0.30, _tiers(None, "25,000", "100,000"), limit_factors=_ded(1.0, 1.0, 1.6)),
            CoverageDef("CYLIAB", "Network Security & Privacy Liability", 0.55, _tiers(None, None, "1,000,000"), limit_factors=FLAT),
        ),
        (L.BUSINESS_OWNERS, L.HOMEOWNERS),
        ("SMALL_BUSINESS", "REMOTE_WORKERS"),
        "PW-SP",
    ),
    L.COMMERCIAL_AUTO: ProductDef(
        "CA-100", L.COMMERCIAL_AUTO, "Commercial Auto",
        "Business auto liability and physical damage for owned fleets up to 50 power units.",
        True, 1500.0,
        (
            CoverageDef("CSL", "Combined Single Limit Liability", 1350.0, _tiers("500,000", "1,000,000", "2,000,000"), limit_factors=_ded(0.85, 1.0, 1.3)),
            CoverageDef("UM", "Uninsured Motorist", 95.0, _tiers("100,000", "500,000", "1,000,000")),
            CoverageDef("COLL", "Collision", 520.0, _tiers("ACV", "ACV", "ACV"), _ded(2500, 1000, 1000), FLAT),
            CoverageDef("COMP", "Comprehensive", 210.0, _tiers("ACV", "ACV", "ACV"), _ded(2500, 1000, 500), FLAT),
            CoverageDef("HNOA", "Hired & Non-Owned Auto", 180.0, _tiers(None, "1,000,000", "2,000,000"), limit_factors=FLAT),
        ),
        (L.BUSINESS_OWNERS, L.COMMERCIAL_PROPERTY),
        ("CONTRACTORS", "DELIVERY", "SERVICE_FLEETS"),
        "UW-CL",
    ),
    L.COMMERCIAL_PROPERTY: ProductDef(
        "CP-100", L.COMMERCIAL_PROPERTY, "Commercial Property",
        "Special-form building, business personal property and business income coverage.",
        True, 1000.0,
        (
            CoverageDef("BLDG", "Building", 0.32, _tiers("Replacement Cost", "Replacement Cost", "RC + Agreed Value"), _ded(5000, 2500, 1000)),
            CoverageDef("BPP", "Business Personal Property", 0.38, _tiers("Replacement Cost", "Replacement Cost", "Replacement Cost")),
            CoverageDef("BI_EE", "Business Income & Extra Expense", 0.20, _tiers(None, "Actual Loss Sustained 12m", "ALS 18m"), limit_factors=_ded(1.0, 1.0, 1.25)),
            CoverageDef("EQB", "Equipment Breakdown", 220.0, _tiers(None, "Included", "Included"), limit_factors=FLAT),
        ),
        (L.COMMERCIAL_AUTO, L.CYBER),
        ("REAL_ESTATE", "MANUFACTURERS", "WHOLESALERS"),
        "UW-CL",
    ),
    L.BUSINESS_OWNERS: ProductDef(
        "BOP-100", L.BUSINESS_OWNERS, "Business Owners Policy (BOP)",
        "Packaged property and general liability for small and mid-sized businesses.",
        True, 650.0,
        (
            CoverageDef("PROP", "Building & Business Personal Property", 0.27, _tiers("Replacement Cost", "Replacement Cost", "Replacement Cost"), _ded(2500, 1000, 500)),
            CoverageDef("GL", "General Liability (per occurrence / aggregate)", 0.85, _tiers("500,000/1,000,000", "1,000,000/2,000,000", "2,000,000/4,000,000")),
            CoverageDef("BI_EE", "Business Income & Extra Expense", 0.12, _tiers("6 months", "12 months", "18 months")),
            CoverageDef("EPLI", "Employment Practices Liability", 340.0, _tiers(None, None, "250,000"), limit_factors=FLAT),
            CoverageDef("DATA", "Data Breach Response", 120.0, _tiers(None, "50,000", "100,000"), limit_factors=_ded(1.0, 1.0, 1.5)),
        ),
        (L.COMMERCIAL_AUTO, L.CYBER),
        ("SMALL_BUSINESS", "RETAIL", "PROFESSIONAL_SERVICES"),
        "UW-CL",
    ),
}


def get_product(lob: L | str) -> ProductDef:
    return PRODUCTS[L(lob)]
