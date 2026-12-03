"""Deterministic, internally-consistent synthetic data generator for the Core Insurance Mock Engine.

Guarantees (verified by tests/test_seed.py):
  * same (seed, as_of) => byte-identical business data
  * premiums come from the pricing engine; billing ledgers reconcile; claims fall inside policy periods
  * named DEMO scenarios exist for every agent pipeline (see DEMO_SCENARIOS / manifest)
"""
from __future__ import annotations

import hashlib
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from app import models as m
from app.core import rules
from app.core.billing import add_months, build_installment_schedule
from app.core.catalog import PRODUCTS, get_product
from app.core.normalize import normalize
from app.core.numbering import SEQUENCE_START, fmt
from app.core.pricing import DiscountContext, PremiumBreakdown, PricingRequest, rate
from app.core.sla import submission_sla_due
from app.schemas.enums import (
    AppetiteFit, BillingStatus, Channel, ClaimStatus, ComplexityTier, CoverageValidationStatus, CreditTier,
    CustomerIntent, CustomerType, Direction, FraudAlertStatus, FraudRiskClass, InstallmentStatus, InteractionType,
    LeadSource, LeadStatus, LeadTier, LifeEventType, LineOfBusiness as L, LossCause, MaritalStatus,
    NotificationStatus, PackageTier, PaymentMethod, PaymentPlan, PolicyStatus, Priority, ProviderType, QuoteStatus,
    RenewalOutcomeType, RiskTier, ServiceCaseStatus, SIUCaseStatus, SIUDisposition, StaffRole, SubmissionChannel,
    SubmissionStatus, TransactionType, UWDecisionType, WatchlistEntityType, WatchlistSource,
)
from app.seed import pools

DEMO_SCENARIOS: dict[str, str] = {
    "HOT_LEAD": "Agent 10: high-intent web-funnel auto lead -> HOT, assign licensed TX rep",
    "INELIGIBLE_LEAD": "Agent 10: lead from unlicensed state (NV) -> INELIGIBLE / partner referral",
    "INVALID_CONTACT_LEAD": "Agent 10: lead with no valid email/phone -> INELIGIBLE",
    "CLEAN_HOME_SUBMISSION": "Agent 9: in-appetite GA homeowners -> APPROVE",
    "WILDFIRE_DECLINE_SUBMISSION": "Agent 9: CO homeowners wildfire score 86 -> DECLINE (HITL sign-off)",
    "REFER_AUTO_SUBMISSION": "Agent 9: auto with 4 violations + 45-day lapse -> REFER",
    "CANNABIS_BOP_SUBMISSION": "Agent 9: cannabis dispensary BOP -> OUT_OF_APPETITE",
    "BOUND_QUOTE_READY": "Agent 1: bound quote within approved UW terms -> issue policy",
    "BOUND_QUOTE_MISMATCH": "Agent 1: bound collision deductible below UW minimum -> MISMATCH_ESCALATED",
    "HIGH_CHURN_RENEWAL": "Agent 2: single-line auto at ~T-88, +24% renewal, recent complaint -> high churn",
    "LOW_CHURN_RENEWAL": "Agent 2: bundled 8-year customer at ~T-60, +3% -> automated notice",
    "LIFE_EVENT_CROSS_SELL": "Agent 4: renter with auto who just bought a home and had a baby",
    "BILLING_GRACE_PERIOD": "Agent 5: monthly payer in grace period, 4-yr tenure -> grace extension/fee waiver",
    "LAPSED_POLICY": "Agent 6: auto policy cancelled for non-payment -> FNOL after cancel = LAPSED_POLICY",
    "STP_GLASS_CLAIM": "Agents 7/8: $640 windshield claim -> STP auto-adjudication",
    "FRAUD_RING_CLAIM": "Agent 8: BI claim sharing watchlisted clinic/attorney/phone with 4 prior claims -> CRITICAL",
    "EARLY_LOSS_CLAIM": "Agent 8: water claim 12 days after inception with recent Coverage C increase -> MEDIUM/HIGH",
    "NICB_VIN_THEFT_CLAIM": "Agent 8: vehicle theft where VIN is on NICB watchlist",
}


@dataclass
class SeedConfig:
    individual_customers: int = 210
    business_customers: int = 30
    leads: int = 150
    submissions: int = 80
    providers_per_type: int = 5


@dataclass
class SeedResult:
    rows: list[Any] = field(default_factory=list)
    manifest: dict[str, dict[str, str]] = field(default_factory=dict)
    sequences: dict[str, int] = field(default_factory=dict)


def _money(x: float) -> float:
    return round(x, 2)


class SeedGenerator:
    def __init__(self, seed: int, as_of: date, config: SeedConfig | None = None):
        self.seed = seed
        self.as_of = as_of
        self.now = datetime.combine(as_of, time(9, 0))
        self.cfg = config or SeedConfig()
        self.rng = random.Random(seed)
        self._id_rng = random.Random(seed * 7919 + 17)
        self._seq = dict(SEQUENCE_START)
        self._phones: set[str] = set()
        self._vins: set[str] = set()
        self.out = SeedResult()
        # registries
        self.customers: list[m.Customer] = []
        self.staff: dict[StaffRole, list[m.StaffMember]] = {}
        self.providers: dict[ProviderType, list[m.ServiceProvider]] = {}
        self.policies: list[m.Policy] = []
        self.policies_by_customer: dict[str, list[m.Policy]] = {}
        self.accounts: dict[str, m.BillingAccount] = {}
        self.claims: list[m.Claim] = []
        self.leads: list[m.Lead] = []
        self._last_quotes: list[m.Quote] = []
        self._customer_by_id: dict[str, m.Customer] = {}

    # ------------------------------------------------------------------ primitives
    def uid(self) -> str:
        return str(uuid.UUID(int=self._id_rng.getrandbits(128), version=4))

    def number(self, kind: str, **kw) -> str:
        n = self._seq[kind]
        self._seq[kind] = n + 1
        return fmt(kind, n, **kw)

    def add(self, *objs: Any) -> None:
        self.out.rows.extend(objs)

    def demo(self, key: str, **refs: str) -> None:
        assert key in DEMO_SCENARIOS, key
        self.out.manifest[key] = {"description": DEMO_SCENARIOS[key], **refs}

    def chance(self, p: float) -> bool:
        return self.rng.random() < p

    def pick(self, seq):
        return seq[self.rng.randrange(len(seq))]

    def weighted(self, options: dict[Any, float]):
        return self.rng.choices(list(options), weights=list(options.values()), k=1)[0]

    def days_ago(self, lo: int, hi: int) -> date:
        return self.as_of - timedelta(days=self.rng.randint(lo, hi))

    def at(self, d: date, hour_lo: int = 8, hour_hi: int = 19) -> datetime:
        return datetime.combine(d, time(self.rng.randint(hour_lo, hour_hi), self.rng.randint(0, 59)))

    def phone(self, area: str) -> str:
        while True:
            p = f"{area}555{self.rng.randint(0, 9999):04d}"
            if p not in self._phones and not p.endswith("1212"):
                self._phones.add(p)
                return p

    def vin(self) -> str:
        chars = "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"
        while True:
            v = "".join(self.rng.choice(chars) for _ in range(17))
            if v not in self._vins:
                self._vins.add(v)
                return v

    def street_address(self) -> str:
        return f"{self.rng.randint(100, 9899)} {self.pick(pools.STREETS)} {self.pick(pools.STREET_TYPES)}"

    def geo(self, state: str | None = None) -> tuple[str, str, str, str]:
        state = state or self.weighted({"TX": 16, "CA": 12, "FL": 11, "NY": 10, "IL": 8, "GA": 8, "OH": 7, "PA": 7,
                                        "NC": 6, "AZ": 6, "CO": 5, "WA": 5})
        city, zips, area = self.pick(pools.GEO[state])
        return state, city, self.pick(zips), area

    def photo(self, d: date, sha: str | None = None) -> dict[str, Any]:
        return {"type": "PHOTO", "filename": f"IMG_{self.rng.randint(1000, 9999)}.jpg",
                "sha256": sha or hashlib.sha256(self.uid().encode()).hexdigest(),
                "captured_at": self.at(d).isoformat(), "device": self.pick(["iPhone 15", "Pixel 8", "Galaxy S24", "iPhone 13"])}

    # ------------------------------------------------------------------ reference data
    def gen_products(self) -> None:
        for p in PRODUCTS.values():
            covs = [{"code": c.code, "name": c.name, "limits": {t.value: c.limits.get(t) for t in PackageTier},
                     "deductibles": {t.value: c.deductibles.get(t) for t in PackageTier} if c.deductibles else {}}
                    for c in p.coverages]
            self.add(m.Product(id=self.uid(), product_code=p.product_code, line_of_business=p.lob, name=p.name,
                               description=p.description, is_commercial=p.is_commercial, coverages=covs,
                               eligible_states=list(p.eligible_states), min_premium=p.min_premium,
                               bundle_partners=[b.value for b in p.bundle_partners],
                               target_segments=list(p.target_segments), kb_reference=p.kb_reference))

    def gen_staff(self) -> None:
        S = StaffRole
        personal = ["PERSONAL_AUTO", "HOMEOWNERS", "RENTERS", "UMBRELLA"]
        commercial = ["BUSINESS_OWNERS", "COMMERCIAL_PROPERTY", "COMMERCIAL_AUTO", "CYBER"]
        territories = {"WEST": ["AZ", "CA", "CO", "WA"], "SOUTH": ["FL", "GA", "NC", "TX"], "NORTHEAST": ["NY", "PA"], "MIDWEST": ["IL", "OH"]}
        specs: list[tuple[StaffRole, int]] = [(S.SALES_REP, 14), (S.UNDERWRITER, 6), (S.UW_OPS, 2), (S.ADJUSTER, 14),
                                              (S.SIU_INVESTIGATOR, 4), (S.SERVICE_SPECIALIST, 6), (S.RETENTION_SPECIALIST, 3), (S.SUPERVISOR, 3)]
        used_names: set[str] = set()
        for role, count in specs:
            for i in range(count):
                while True:
                    name = f"{self.pick(pools.FIRST_NAMES)} {self.pick(pools.LAST_NAMES)}"
                    if name not in used_names:
                        used_names.add(name)
                        break
                terr = list(territories)[i % 4]
                st = territories[terr] + (["TX", "FL"] if i % 3 == 0 and terr != "SOUTH" else [])
                kw: dict[str, Any] = dict(territory=terr, licensed_states=sorted(set(st)))
                if role is S.SALES_REP:
                    kw.update(specialties=(commercial if i % 5 == 4 else personal + (["TERM_LIFE"] if i % 2 else ["VALUABLE_ARTICLES"])),
                              capacity=40, current_workload=self.rng.randint(8, 42), performance_score=round(self.rng.uniform(0.12, 0.38), 3))
                elif role is S.UNDERWRITER:
                    kw.update(specialties=commercial if i >= 4 else personal + ["TERM_LIFE", "VALUABLE_ARTICLES"],
                              licensed_states=list(rules.LICENSED_STATES), authority_limit=250_000 if i < 4 else 2_000_000,
                              capacity=30, current_workload=self.rng.randint(5, 28), performance_score=round(self.rng.uniform(0.7, 0.95), 3))
                elif role is S.ADJUSTER:
                    tiers = [ComplexityTier.SIMPLE, ComplexityTier.MODERATE, ComplexityTier.COMPLEX, ComplexityTier.CATASTROPHIC]
                    tier = tiers[min(3, i // 4)]
                    spec = [["AUTO_PHYSICAL_DAMAGE", "GLASS"], ["AUTO_PHYSICAL_DAMAGE", "AUTO_BODILY_INJURY"],
                            ["PROPERTY", "LIABILITY"], ["COMMERCIAL", "PROPERTY", "LIABILITY"]][i % 4]
                    kw.update(specialties=spec, max_complexity=tier, licensed_states=list(rules.LICENSED_STATES) if i % 2 else st,
                              authority_limit={ComplexityTier.SIMPLE: 10_000, ComplexityTier.MODERATE: 25_000,
                                               ComplexityTier.COMPLEX: 100_000, ComplexityTier.CATASTROPHIC: 500_000}[tier],
                              capacity=60 if tier is ComplexityTier.SIMPLE else 35, current_workload=self.rng.randint(10, 40),
                              performance_score=round(self.rng.uniform(0.7, 0.97), 3))
                elif role is S.SIU_INVESTIGATOR:
                    kw.update(specialties=["FRAUD_RINGS", "BODILY_INJURY", "PROPERTY_ARSON", "AUTO_THEFT"][i:i + 1] + ["GENERAL"],
                              licensed_states=list(rules.LICENSED_STATES), capacity=20, current_workload=self.rng.randint(4, 16))
                elif role is S.SUPERVISOR:
                    kw.update(specialties=["UNDERWRITING", "CLAIMS", "RETENTION"][i:i + 1], authority_limit=1_000_000,
                              licensed_states=list(rules.LICENSED_STATES))
                else:
                    kw.update(capacity=50, current_workload=self.rng.randint(5, 45))
                first, last = name.split(" ", 1)
                staff = m.StaffMember(id=self.uid(), employee_number=self.number("employee"), role=role, full_name=name,
                                      email=f"{first.lower()}.{last.lower()}@insureos.example.com", **kw)
                self.staff.setdefault(role, []).append(staff)
                self.add(staff)

    def gen_providers(self) -> None:
        stems = {
            ProviderType.BODY_SHOP: ["Collision Center", "Auto Body", "Paint & Body"],
            ProviderType.MEDICAL_CLINIC: ["Urgent Care", "Medical Group", "Health Clinic"],
            ProviderType.CHIROPRACTOR: ["Chiropractic", "Spine & Wellness"],
            ProviderType.ATTORNEY: ["Law Group", "Injury Attorneys", "& Partners LLP"],
            ProviderType.TOWING: ["Towing", "Roadside & Recovery"],
            ProviderType.CONTRACTOR: ["Restoration", "Roofing & Construction", "Builders"],
            ProviderType.WATER_MITIGATION: ["Water Restoration", "Dry-Out Services"],
        }
        for ptype, stem_list in stems.items():
            for _ in range(self.cfg.providers_per_type):
                state, city, z, area = self.geo()
                name = f"{self.pick(pools.LAST_NAMES)} {self.pick(stem_list)}"
                self._add_provider(ptype, name, state, city, z, area, preferred=self.chance(0.5))
        # Fraud-ring network (Houston, TX)
        self.ring = {
            "clinic": self._add_provider(ProviderType.MEDICAL_CLINIC, "Metro Spine & Rehab Center", "TX", "Houston", "77056", "713",
                                         address="4410 Westheimer Rd Ste 210"),
            "attorney": self._add_provider(ProviderType.ATTORNEY, "Kane & Associates Injury Law", "TX", "Houston", "77056", "713",
                                           address="4410 Westheimer Rd Ste 300"),
            "tow": self._add_provider(ProviderType.TOWING, "Rapid Recovery Towing", "TX", "Houston", "77019", "713"),
            "body_shop": self._add_provider(ProviderType.BODY_SHOP, "Precision Collision Center", "TX", "Houston", "77019", "713"),
        }

    def _add_provider(self, ptype, name, state, city, z, area, preferred=False, address=None) -> m.ServiceProvider:
        p = m.ServiceProvider(id=self.uid(), provider_type=ptype, name=name, tax_id=f"{self.rng.randint(10, 99)}-{self.rng.randint(1000000, 9999999)}",
                              phone=self.phone(area), address_line1=address or self.street_address(), city=city, state=state,
                              zip_code=z, preferred_network=preferred)
        self.providers.setdefault(ptype, []).append(p)
        self.add(p)
        return p

    # ------------------------------------------------------------------ customers
    def make_customer(self, *, state: str | None = None, business: bool = False, **over: Any) -> m.Customer:
        st, city, z, area = self.geo(state)
        first, last = self.pick(pools.FIRST_NAMES), self.pick(pools.LAST_NAMES)
        n = self._seq["customer"]
        since = over.pop("customer_since", None) or self.days_ago(30, 365 * 14)
        kw: dict[str, Any]
        if business:
            klass = self.weighted({"OFFICE": 4, "PROFESSIONAL_SERVICES": 3, "MEDICAL_OFFICE": 2, "RETAIL": 4, "WHOLESALE": 2,
                                   "ARTISAN_CONTRACTOR": 3, "RESTAURANT": 2, "AUTO_REPAIR": 1, "MANUFACTURING_LIGHT": 1})
            bname = self.pick(pools.BUSINESS_CLASSES[klass][0])
            if any(c.business_name == bname for c in self.customers):
                bname = f"{bname} of {city}"
            kw = dict(customer_type=CustomerType.BUSINESS, first_name=first, last_name=last, business_name=bname,
                      email=f"office{n}@{bname.lower().replace(' ', '').replace('&', '')[:18]}.example.com",
                      occupation="Business Owner", annual_income=None, homeowner=False, household_size=1, dependents=0,
                      tags=[f"CLASS:{klass}"], credit_tier=self.weighted({CreditTier.EXCELLENT: 3, CreditTier.GOOD: 5, CreditTier.FAIR: 2}))
        else:
            age = self.rng.choices([self.rng.randint(19, 29), self.rng.randint(30, 49), self.rng.randint(50, 64), self.rng.randint(65, 82)],
                                   weights=[22, 40, 25, 13])[0]
            married = self.chance(0.15 if age < 27 else 0.6)
            dependents = self.rng.choice([0, 1, 2, 3]) if married and 26 < age < 55 else 0
            income = round(self.rng.lognormvariate(11.2, 0.45), -2) if age < 66 else round(self.rng.uniform(35_000, 90_000), -2)
            homeowner = self.chance(min(0.9, 0.1 + (age - 22) * 0.018 + (income - 50_000) / 400_000))
            if st == "CA":
                homeowner = homeowner and self.chance(0.5)
            kw = dict(customer_type=CustomerType.INDIVIDUAL, first_name=first, last_name=last,
                      email=f"{first.lower()}.{last.lower()}{n % 1000}@{self.pick(['example.com', 'example.net', 'example.org'])}",
                      date_of_birth=date(self.as_of.year - age, self.rng.randint(1, 12), self.rng.randint(1, 28)),
                      marital_status=MaritalStatus.MARRIED if married else self.weighted({MaritalStatus.SINGLE: 7, MaritalStatus.DIVORCED: 2, MaritalStatus.WIDOWED: 1 if age > 60 else 0.01}),
                      household_size=1 + int(married) + dependents, dependents=dependents,
                      occupation="Retired" if age >= 66 else self.pick(pools.OCCUPATIONS), annual_income=income,
                      homeowner=homeowner,
                      credit_tier=self.weighted({CreditTier.EXCELLENT: 25, CreditTier.GOOD: 45, CreditTier.FAIR: 20, CreditTier.POOR: 10}),
                      tags=[])
        kw.update(phone=self.phone(area), address_line1=self.street_address(), city=city, state=st, zip_code=z,
                  customer_since=since, engagement_score=round(self.rng.uniform(15, 95), 1),
                  preferred_channel=self.weighted({Channel.EMAIL: 5, Channel.SMS: 3, Channel.PHONE: 2, Channel.PORTAL: 2}),
                  life_events=[])
        kw.update(over)
        c = m.Customer(id=self.uid(), customer_number=self.number("customer"), lifetime_value=0.0, **kw)
        self.customers.append(c)
        self._customer_by_id[c.id] = c
        self.add(c)
        return c

    def tenure_years(self, c: m.Customer) -> int:
        return (self.as_of - c.customer_since).days // 365

    # ------------------------------------------------------------------ risk generators
    def driver(self, name: str, age: int, rel: str = "NAMED_INSURED", bad: bool = False) -> dict:
        return {"name": name, "age": age, "years_licensed": max(0, age - 16 - self.rng.randint(0, 3)), "relationship": rel,
                "at_fault_accidents_3y": self.weighted({0: 80, 1: 15, 2: 5}) if not bad else 2,
                "violations_3y": self.weighted({0: 70, 1: 20, 2: 8, 3: 2}) if not bad else 4,
                "dui_5y": False, "license_suspended": False}

    def vehicle(self, *, lienholder: bool | None = None, value_cap: float | None = None, usage: str | None = None) -> dict:
        make, model, body, new_val = self.pick(pools.VEHICLES)
        year = self.rng.randint(self.as_of.year - 12, self.as_of.year)
        value = round(new_val * (0.86 ** (self.as_of.year - year)) * self.rng.uniform(0.9, 1.08), -2)
        if value_cap:
            value = min(value, value_cap)
        fin = self.chance(0.45) if lienholder is None else lienholder
        return {"vin": self.vin(), "year": year, "make": make, "model": model, "body_type": body, "value": max(value, 2500.0),
                "usage": usage or self.weighted({"COMMUTE": 6, "PLEASURE": 3, "BUSINESS": 1}),
                "annual_mileage": self.rng.randint(4, 22) * 1000, "salvage_title": False, "anti_theft": self.chance(0.35),
                "lienholder": self.pick(pools.LIENHOLDERS) if fin and year >= self.as_of.year - 5 else None}

    def auto_risk(self, c: m.Customer, *, vehicles: int | None = None, bad: bool = False, lapse: int = 0) -> dict:
        age = self.as_of.year - c.date_of_birth.year if c.date_of_birth else 40
        drivers = [self.driver(f"{c.first_name} {c.last_name}", max(18, age), bad=bad)]
        if c.marital_status is MaritalStatus.MARRIED:
            drivers.append(self.driver(f"{self.pick(pools.FIRST_NAMES)} {c.last_name}", max(18, age + self.rng.randint(-4, 4)), "SPOUSE"))
        if c.dependents and age > 42 and self.chance(0.4):
            drivers.append(self.driver(f"{self.pick(pools.FIRST_NAMES)} {c.last_name}", self.rng.randint(16, 19), "CHILD"))
        n = vehicles or min(len(drivers) + (1 if self.chance(0.15) else 0), 4)
        return {"lob": "PERSONAL_AUTO", "garaging_zip": c.zip_code, "drivers": drivers, "vehicles": [self.vehicle() for _ in range(n)],
                "prior_insurance_lapse_days": lapse, "prior_carrier": self.pick(pools.PRIOR_CARRIERS),
                "telematics_opt_in": self.chance(0.25)}

    def home_risk(self, c: m.Customer, *, profile: str = "clean", **over: Any) -> dict:
        built = self.rng.randint(1955, self.as_of.year - 2)
        sqft = self.rng.randint(1100, 4200)
        wildfire = pools.WILDFIRE_CITIES.get(c.city, 10) + self.rng.randint(-10, 12)
        coastal = c.city in pools.COASTAL_CITIES
        r = {"lob": "HOMEOWNERS", "property_address": f"{c.address_line1}, {c.city}, {c.state} {c.zip_code}", "year_built": built,
             "construction": self.weighted({"FRAME": 5, "MASONRY_VENEER": 3, "MASONRY": 2, "FIRE_RESISTIVE": 0.3}),
             "square_feet": sqft, "stories": self.weighted({1: 5, 2: 4, 3: 1}),
             "roof_type": self.weighted({"ASPHALT_SHINGLE": 7, "METAL": 1, "TILE": 1.5 if c.state in ("FL", "AZ", "CA") else 0.2, "SLATE": 0.3}),
             "roof_age_years": self.rng.randint(1, 15), "protection_class": self.weighted({2: 2, 3: 4, 4: 4, 5: 3, 6: 2, 7: 1, 8: 0.5}),
             "coverage_a_dwelling": round(sqft * self.rng.uniform(165, 260), -3),
             "distance_to_coast_miles": round(self.rng.uniform(1.5, 12), 1) if coastal else round(self.rng.uniform(40, 400), 0),
             "flood_zone": self.weighted({"X": 8, "AE": 1.5 if coastal else 0.2}), "wildfire_score": max(0, min(59, wildfire)),
             "occupancy": "OWNER", "vacancy_days": 0, "wood_stove": self.chance(0.06), "swimming_pool": self.chance(0.18),
             "trampoline": False, "dog_breed": self.pick([None, None, None, "LABRADOR", "BEAGLE", "GOLDEN RETRIEVER"]),
             "updated_electrical": True, "updated_plumbing": True, "monitored_alarm": self.chance(0.3),
             "mortgagee": self.pick(pools.MORTGAGEES) if self.chance(0.7) else None}
        if self.as_of.year - built > 50:
            r["updated_electrical"] = r["updated_plumbing"] = True
        if profile == "refer":
            choice = self.pick(["roof", "wildfire", "dog", "coverage"])
            if choice == "roof":
                r["roof_age_years"] = self.rng.randint(18, 24)
                r["updated_plumbing"] = False
                r["year_built"] = self.as_of.year - self.rng.randint(55, 80)
            elif choice == "wildfire":
                r["wildfire_score"] = self.rng.randint(61, 78)
            elif choice == "dog":
                r["dog_breed"] = "ROTTWEILER"
                r["trampoline"] = True
            else:
                r["coverage_a_dwelling"] = round(self.rng.uniform(1.6e6, 2.4e6), -3)
        elif profile == "decline":
            choice = self.pick(["wildfire", "roof", "vacant"])
            if choice == "wildfire":
                r["wildfire_score"] = self.rng.randint(81, 95)
            elif choice == "roof":
                r["roof_age_years"] = self.rng.randint(27, 34)
                r["roof_type"] = "ASPHALT_SHINGLE"
            else:
                r["vacancy_days"] = self.rng.randint(75, 200)
        r.update(over)
        return r

    def renters_risk(self, c: m.Customer) -> dict:
        return {"lob": "RENTERS", "property_address": f"{c.address_line1} Apt {self.rng.randint(1, 40)}, {c.city}, {c.state} {c.zip_code}",
                "coverage_c_personal_property": float(self.rng.choice([15000, 20000, 25000, 30000, 40000, 50000])),
                "construction": self.weighted({"FRAME": 4, "MASONRY": 3, "FIRE_RESISTIVE": 2}),
                "protection_class": self.rng.randint(2, 6), "dog_breed": None}

    def umbrella_risk(self, c: m.Customer, vehicles: int) -> dict:
        return {"lob": "UMBRELLA", "requested_limit": self.weighted({1_000_000: 7, 2_000_000: 2, 5_000_000: 1}),
                "underlying_auto_bi_per_occurrence": 500_000, "underlying_home_liability": 300_000,
                "vehicles_count": vehicles, "youthful_drivers": 0, "properties_count": 1 + int(self.chance(0.1)),
                "watercraft": self.chance(0.1), "swimming_pool": self.chance(0.2)}

    def life_risk(self, c: m.Customer) -> dict:
        age = self.as_of.year - c.date_of_birth.year if c.date_of_birth else 40
        income = c.annual_income or 60_000
        return {"lob": "TERM_LIFE", "insured_age": min(max(age, 18), 70),
                "face_amount": float(min(3_000_000, max(100_000, round(income * self.rng.choice([8, 10, 12]), -5)))),
                "term_years": self.weighted({10: 1, 15: 1, 20: 4, 30: 2}), "tobacco_user": self.chance(0.1),
                "health_class": self.weighted({"PREFERRED_PLUS": 2, "PREFERRED": 3, "STANDARD_PLUS": 3, "STANDARD": 2}),
                "hazardous_avocation": self.chance(0.04), "beneficiaries": ["Spouse"] if c.marital_status is MaritalStatus.MARRIED else ["Estate"]}

    def valuables_risk(self) -> dict:
        items = [{"category": cat, "description": desc, "appraised_value": float(round(self.rng.uniform(lo, hi), -2)),
                  "appraisal_age_years": self.rng.randint(0, 6)}
                 for cat, desc, lo, hi in self.rng.sample([("JEWELRY", "Diamond engagement ring", 6000, 28000),
                                                           ("WATCHES", "Swiss automatic wristwatch", 4000, 18000),
                                                           ("FINE_ART", "Oil on canvas, signed", 3000, 40000),
                                                           ("JEWELRY", "Pearl necklace", 2000, 9000),
                                                           ("MUSICAL_INSTRUMENTS", "Vintage acoustic guitar", 2500, 12000)], k=self.rng.randint(1, 3))]
        return {"lob": "VALUABLE_ARTICLES", "items": items, "stored_in_safe": self.chance(0.4), "monitored_alarm": self.chance(0.4)}

    def cyber_risk(self, c: m.Customer) -> dict:
        biz = c.customer_type is CustomerType.BUSINESS
        return {"lob": "CYBER", "insured_type": "SMALL_BUSINESS" if biz else "HOUSEHOLD",
                "annual_revenue": float(round(self.rng.uniform(400_000, 6_000_000), -4)) if biz else 0.0,
                "employees": self.rng.randint(3, 60) if biz else 0, "records_held": self.rng.randint(500, 80_000) if biz else 0,
                "mfa_enabled": self.chance(0.7), "offline_backups": self.chance(0.6), "prior_incidents_3y": self.weighted({0: 9, 1: 1}),
                "industry": next((t.split(":")[1] for t in c.tags if t.startswith("CLASS:")), None)}

    def commercial_property_risk(self, c: m.Customer, lob: L, *, klass: str | None = None) -> dict:
        klass = klass or next((t.split(":")[1] for t in c.tags if t.startswith("CLASS:")), "OFFICE")
        owns_building = self.chance(0.4)
        revenue = float(round(self.rng.uniform(350_000, 6_500_000), -4))
        return {"lob": lob.value, "business_name": c.business_name or f"{c.last_name} Enterprises", "business_class": klass,
                "naics_code": pools.BUSINESS_CLASSES[klass][1], "annual_revenue": revenue, "employees": self.rng.randint(3, 70),
                "years_in_business": self.rng.randint(1, 30), "property_address": f"{c.address_line1}, {c.city}, {c.state} {c.zip_code}",
                "building_value": float(round(self.rng.uniform(600_000, 3_500_000), -4)) if owns_building else 0.0,
                "business_personal_property": float(round(self.rng.uniform(60_000, 650_000), -3)),
                "business_income_limit": float(round(revenue * 0.3, -3)) if lob is L.COMMERCIAL_PROPERTY else 0.0,
                "construction": self.weighted({"FRAME": 2, "JOISTED_MASONRY": 4, "NON_COMBUSTIBLE": 2, "MASONRY_NON_COMBUSTIBLE": 2, "FIRE_RESISTIVE": 1}),
                "year_built": self.rng.randint(1960, self.as_of.year - 1), "sprinklered": self.chance(0.45),
                "protection_class": self.rng.randint(2, 7),
                "cooking_with_hood_suppression": (self.chance(0.85) if klass == "RESTAURANT" else None),
                "wildfire_score": pools.WILDFIRE_CITIES.get(c.city, 10), "flood_zone": "X"}

    def commercial_auto_risk(self, c: m.Customer, *, bad: bool = False) -> dict:
        n = self.rng.randint(2, 9)
        vehicles = []
        for _ in range(n):
            make, model, wc, val = self.pick(pools.COMMERCIAL_VEHICLES)
            year = self.rng.randint(self.as_of.year - 9, self.as_of.year)
            vehicles.append({"vin": self.vin(), "year": year, "make": make, "model": model, "weight_class": wc,
                             "value": float(round(val * 0.88 ** (self.as_of.year - year), -2))})
        drivers = n + self.rng.randint(0, 3)
        return {"lob": "COMMERCIAL_AUTO", "business_class": next((t.split(":")[1] for t in c.tags if t.startswith("CLASS:")), "ARTISAN_CONTRACTOR"),
                "vehicles": vehicles, "drivers_count": drivers, "drivers_with_major_violations": (drivers // 2 if bad else self.weighted({0: 8, 1: 2})),
                "radius_miles": self.rng.choice([25, 50, 120, 250]) if not bad else 650, "hazmat": False,
                "years_in_business": self.rng.randint(1, 25), "garaging_zip": c.zip_code}

    def risk_for(self, c: m.Customer, lob: L, *, profile: str = "clean", vehicles: int = 1) -> dict:
        match lob:
            case L.PERSONAL_AUTO:
                return self.auto_risk(c, bad=profile != "clean", lapse=45 if profile != "clean" else 0)
            case L.HOMEOWNERS:
                return self.home_risk(c, profile=profile)
            case L.RENTERS:
                return self.renters_risk(c)
            case L.UMBRELLA:
                return self.umbrella_risk(c, vehicles)
            case L.TERM_LIFE:
                return self.life_risk(c)
            case L.VALUABLE_ARTICLES:
                return self.valuables_risk()
            case L.CYBER:
                return self.cyber_risk(c)
            case L.COMMERCIAL_AUTO:
                return self.commercial_auto_risk(c, bad=profile != "clean")
            case _:
                return self.commercial_property_risk(c, lob)

    # ------------------------------------------------------------------ pricing helpers
    def price(self, c: m.Customer, lob: L, risk: dict, *, tier: PackageTier, plan: PaymentPlan, autopay: bool = False,
              multi: bool = False, telematics: bool = False, prior_losses: int = 0, claims_free: int = 0,
              deductibles: dict[str, float] | None = None) -> PremiumBreakdown:
        protective = bool(risk.get("monitored_alarm") or any(v.get("anti_theft") for v in risk.get("vehicles", []) if isinstance(v, dict)))
        req = PricingRequest(line_of_business=lob, state=c.state, zip_code=c.zip_code, risk_details=risk, package_tier=tier,
                             payment_plan=plan, credit_tier=c.credit_tier, prior_losses_count=prior_losses,
                             deductible_overrides=deductibles or {},
                             discount_context=DiscountContext(multi_policy=multi, autopay=autopay, telematics=telematics,
                                                              loyalty_years=self.tenure_years(c), claims_free_years=claims_free,
                                                              protective_devices=protective))
        return rate(req, as_of_year=self.as_of.year)

    @staticmethod
    def coverages_json(pb: PremiumBreakdown) -> list[dict]:
        return [cp.model_dump() for cp in pb.coverages]

    # ------------------------------------------------------------------ policies & billing
    def make_policy(self, c: m.Customer, lob: L, *, risk: dict | None = None, effective: date | None = None,
                    status: PolicyStatus = PolicyStatus.ACTIVE, inception: date | None = None, tier: PackageTier | None = None,
                    plan: PaymentPlan | None = None, autopay: bool | None = None, multi: bool = False,
                    quote: m.Quote | None = None, pb: PremiumBreakdown | None = None, renewal_change: float | None = None,
                    deductibles: dict[str, float] | None = None, billing: str = "normal") -> m.Policy:
        risk = risk or self.risk_for(c, lob)
        effective = effective or self.days_ago(1, 364)
        inception = inception or max(c.customer_since, effective - timedelta(days=365 * self.rng.randint(0, 8)))
        inception = min(inception, effective)
        if c.customer_since > inception:
            c.customer_since = inception
        renewals = max(0, (effective - inception).days // 365)
        tier = tier or self.weighted({PackageTier.BASIC: 2, PackageTier.RECOMMENDED: 5, PackageTier.PREMIER: 2})
        plan = plan or self.weighted({PaymentPlan.MONTHLY: 5, PaymentPlan.ANNUAL: 2, PaymentPlan.SEMI_ANNUAL: 2, PaymentPlan.QUARTERLY: 1})
        autopay = (self.chance(0.65) if plan is PaymentPlan.MONTHLY else self.chance(0.3)) if autopay is None else autopay
        telematics = lob is L.PERSONAL_AUTO and bool(risk.get("telematics_opt_in"))
        if pb is None:
            pb = self.price(c, lob, risk, tier=tier, plan=plan, autopay=autopay, multi=multi, telematics=telematics,
                            claims_free=self.tenure_years(c) if self.chance(0.7) else 0, deductibles=deductibles)
        expiration = add_months(effective, 12)
        total = pb.total_premium
        renewal_premium = None
        if status is PolicyStatus.ACTIVE and (expiration - self.as_of).days <= 120:
            change = renewal_change if renewal_change is not None else self.weighted(
                {self.rng.uniform(0.01, 0.07): 60, self.rng.uniform(0.07, 0.15): 25, self.rng.uniform(0.15, 0.32): 15})
            renewal_premium = _money(total * (1 + change))
        interests = []
        if lob is L.HOMEOWNERS and risk.get("mortgagee"):
            interests.append({"type": "MORTGAGEE", "name": risk["mortgagee"], "loan_number": f"LN{self.rng.randint(10**7, 10**8 - 1)}"})
        if lob is L.PERSONAL_AUTO:
            interests += [{"type": "LIENHOLDER", "name": v["lienholder"], "vin": v["vin"]} for v in risk["vehicles"] if v.get("lienholder")]
        num = self.number("policy", lob=lob, state=c.state)
        p = m.Policy(
            id=self.uid(), policy_number=num, customer_id=c.id, quote_id=quote.id if quote else None, line_of_business=lob,
            product_code=get_product(lob).product_code, state=c.state, status=status, risk_tier=pb.risk_tier,
            effective_date=effective, expiration_date=expiration, original_inception_date=inception, term_months=12,
            coverages=self.coverages_json(pb), insured_risks=risk, endorsements=[],
            discounts=[d.model_dump() for d in pb.discounts], additional_interests=interests, total_premium=total,
            prior_term_premium=_money(total / (1 + self.rng.uniform(-0.03, 0.1))) if renewals else None,
            renewal_premium=renewal_premium, payment_plan=plan, renewal_count=renewals, telematics_enrolled=telematics,
            documents=[{"document_type": t, "document_id": f"DOC-{num}-{t[:3]}", "url": f"/documents/{num}/{t.lower()}.pdf"}
                       for t in ("DECLARATIONS", "POLICY_JACKET", "ID_CARD" if lob in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO) else "EVIDENCE_OF_INSURANCE")],
            producer_id=self.pick(self.staff[StaffRole.SALES_REP]).id,
            issued_at=self.at(effective - timedelta(days=self.rng.randint(1, 20)) if not quote else effective),
        )
        if status is PolicyStatus.CANCELLED:
            p.cancelled_at = self.at(self.days_ago(5, 40))
            p.cancellation_reason = "NON_PAYMENT"
        self.policies.append(p)
        self.policies_by_customer.setdefault(c.id, []).append(p)
        c.lifetime_value = _money(c.lifetime_value + total * (renewals + 1))
        self.add(p)
        self.make_billing(p, c, autopay=autopay, mode=billing)
        return p

    def make_billing(self, p: m.Policy, c: m.Customer, *, autopay: bool, mode: str = "normal") -> m.BillingAccount:
        """mode: normal | delinquent | grace | cancelled"""
        if p.status is PolicyStatus.CANCELLED:
            mode = "cancelled"
        sched = build_installment_schedule(p.total_premium, p.payment_plan, p.effective_date, autopay=autopay)
        method = PaymentMethod.ACH if autopay else self.weighted({PaymentMethod.CARD: 5, PaymentMethod.ACH: 3, PaymentMethod.CHECK: 1})
        acct = m.BillingAccount(id=self.uid(), account_number=self.number("billing_account"), customer_id=c.id, policy_id=p.id,
                                payment_plan=p.payment_plan, payment_method=method, autopay_enabled=autopay, status=BillingStatus.CURRENT)
        self.accounts[p.id] = acct
        self.add(acct)
        closed = p.status in (PolicyStatus.EXPIRED, PolicyStatus.NON_RENEWED, PolicyStatus.LAPSED)
        due_list = [s for s in sched if s.due_date <= self.as_of]
        last_due_idx = len(due_list) - 1
        billed = paid = past_due = 0.0
        txns: list[m.BillingTransaction] = []
        grace_days = rules.grace_period_days(p.state)
        nsf = 0
        for i, s in enumerate(sched):
            inst = m.BillingInstallment(id=self.uid(), billing_account_id=acct.id, installment_number=s.installment_number,
                                        due_date=s.due_date, amount=s.amount, installment_fee=s.installment_fee,
                                        status=InstallmentStatus.SCHEDULED)
            self.add(inst)
            if s.due_date > self.as_of and not closed:
                if mode == "cancelled":
                    inst.status = InstallmentStatus.CANCELLED
                continue
            charge = _money(s.amount + s.installment_fee)
            txns.append(m.BillingTransaction(id=self.uid(), billing_account_id=acct.id, transaction_type=TransactionType.CHARGE,
                                             amount=charge, description=f"Installment {s.installment_number} premium + fee",
                                             posted_at=self.at(s.due_date - timedelta(days=20)), reference=f"INV-{acct.account_number}-{s.installment_number}"))
            billed += charge
            unpaid = (mode in ("delinquent", "grace", "cancelled") and i == last_due_idx)
            if unpaid:
                inst.status = InstallmentStatus.PAST_DUE
                past_due += charge
                continue
            late = not autopay and self.chance(0.06)
            paid_on = s.due_date + timedelta(days=self.rng.randint(1, 6)) if late else s.due_date - timedelta(days=self.rng.randint(0, 3))
            paid_on = min(paid_on, self.as_of)
            if not autopay and self.chance(0.02):
                nsf += 1
                txns.append(m.BillingTransaction(id=self.uid(), billing_account_id=acct.id, transaction_type=TransactionType.NSF,
                                                 amount=rules.NSF_FEE, description="Returned payment (NSF) fee",
                                                 posted_at=self.at(paid_on), reference=None))
                billed += rules.NSF_FEE
                paid += rules.NSF_FEE
                txns.append(m.BillingTransaction(id=self.uid(), billing_account_id=acct.id, transaction_type=TransactionType.PAYMENT,
                                                 amount=-rules.NSF_FEE, description="NSF fee payment", posted_at=self.at(paid_on), reference=None))
            if late:
                txns.append(m.BillingTransaction(id=self.uid(), billing_account_id=acct.id, transaction_type=TransactionType.FEE,
                                                 amount=rules.LATE_FEE, description="Late fee", posted_at=self.at(s.due_date + timedelta(days=1)), reference=None))
                billed += rules.LATE_FEE
                charge += rules.LATE_FEE
            inst.status = InstallmentStatus.PAID
            inst.paid_at = self.at(paid_on)
            txns.append(m.BillingTransaction(id=self.uid(), billing_account_id=acct.id, transaction_type=TransactionType.PAYMENT,
                                             amount=-charge, description=f"Payment received ({method.value})", posted_at=inst.paid_at,
                                             reference=f"PMT-{self.rng.randint(10**8, 10**9 - 1)}"))
            paid += charge
        self.add(*txns)
        acct.total_billed, acct.total_paid = _money(billed), _money(paid)
        acct.balance_due = _money(billed - paid)
        acct.past_due_amount = _money(past_due)
        acct.nsf_count_12m = nsf
        future = [s for s in sched if s.due_date > self.as_of]
        acct.next_due_date = future[0].due_date if future and not closed and mode != "cancelled" else None
        if closed:
            acct.status = BillingStatus.CLOSED
        elif mode == "cancelled":
            acct.status = BillingStatus.CANCELLED_NONPAY
        elif mode in ("delinquent", "grace"):
            last_due = due_list[last_due_idx].due_date
            acct.grace_period_end = last_due + timedelta(days=grace_days)
            acct.status = BillingStatus.GRACE_PERIOD if acct.grace_period_end >= self.as_of else BillingStatus.PAST_DUE
        elif p.payment_plan is PaymentPlan.ANNUAL:
            acct.status = BillingStatus.PAID_IN_FULL
        return acct

    # ------------------------------------------------------------------ book of business
    def gen_book(self) -> None:
        for i in range(self.cfg.individual_customers):
            c = self.make_customer()
            lines: list[L] = []
            if self.chance(0.88):
                lines.append(L.PERSONAL_AUTO)
            if c.homeowner and c.state != "CA":
                lines.append(L.HOMEOWNERS)
            elif self.chance(0.45):
                lines.append(L.RENTERS)
            if not lines:
                lines.append(L.RENTERS)
            if L.HOMEOWNERS in lines and L.PERSONAL_AUTO in lines and (c.annual_income or 0) > 110_000 and self.chance(0.5):
                lines.append(L.UMBRELLA)
            if c.dependents and self.chance(0.4):
                lines.append(L.TERM_LIFE)
            if (c.annual_income or 0) > 90_000 and self.chance(0.12):
                lines.append(L.VALUABLE_ARTICLES)
            if self.chance(0.05):
                lines.append(L.CYBER)
            self._issue_lines(c, lines)
            if self.chance(0.12):  # recent life event signal for cross-sell
                ev = self.pick([LifeEventType.NEW_VEHICLE, LifeEventType.MARRIAGE, LifeEventType.NEW_CHILD, LifeEventType.RELOCATION,
                                LifeEventType.NEW_HOME, LifeEventType.TEEN_DRIVER, LifeEventType.RETIREMENT])
                c.life_events = [{"type": ev.value, "date": self.days_ago(3, 120).isoformat(), "source": "CRM_WEBHOOK"}]
        for _ in range(self.cfg.business_customers):
            c = self.make_customer(business=True)
            lines = [self.weighted({L.BUSINESS_OWNERS: 7, L.COMMERCIAL_PROPERTY: 3})]
            if c.state not in ("NY", "FL") and self.chance(0.45):
                lines.append(L.COMMERCIAL_AUTO)
            if self.chance(0.35):
                lines.append(L.CYBER)
            self._issue_lines(c, lines)

    def _issue_lines(self, c: m.Customer, lines: list[L]) -> None:
        multi = sum(1 for lob in lines if lob in rules.MULTI_POLICY_ELIGIBLE) >= 2
        n_vehicles = 1
        base_eff = self.days_ago(1, 364)
        roll = self.rng.random()
        for idx, lob in enumerate(lines):
            risk = self.risk_for(c, lob, vehicles=n_vehicles)
            if lob is L.PERSONAL_AUTO:
                n_vehicles = len(risk["vehicles"])
            status, eff, billing = PolicyStatus.ACTIVE, base_eff if idx == 0 or self.chance(0.6) else self.days_ago(1, 364), "normal"
            if roll < 0.04:
                status, eff = self.weighted({PolicyStatus.EXPIRED: 2, PolicyStatus.NON_RENEWED: 1, PolicyStatus.LAPSED: 2}), self.days_ago(380, 700)
            elif roll < 0.07 and idx == 0:
                status = PolicyStatus.CANCELLED
                eff = self.days_ago(60, 250)
            elif roll < 0.14 and idx == 0:
                billing = "delinquent"
            self.make_policy(c, lob, risk=risk, effective=eff, status=status, multi=multi, billing=billing)

    def gen_renewal_history(self) -> None:
        for p in self.policies:
            if p.status in (PolicyStatus.EXPIRED, PolicyStatus.NON_RENEWED, PolicyStatus.LAPSED):
                change = self.rng.uniform(0.12, 0.35)
                outcome = {PolicyStatus.EXPIRED: RenewalOutcomeType.SHOPPED_AND_LEFT, PolicyStatus.LAPSED: RenewalOutcomeType.LAPSED,
                           PolicyStatus.NON_RENEWED: RenewalOutcomeType.NON_RENEWED_BY_CARRIER}[p.status]
                self._renewal(p, p.expiration_date, p.total_premium, change, outcome, churn=self.rng.uniform(55, 92))
            for k in range(min(p.renewal_count, 2)):
                term_end = add_months(p.effective_date, -12 * k)
                change = self.weighted({self.rng.uniform(-0.02, 0.06): 70, self.rng.uniform(0.06, 0.18): 30})
                prior = _money(p.total_premium / (1 + change) * (0.97 ** k))
                self._renewal(p, term_end, prior, change, RenewalOutcomeType.RENEWED, churn=self.rng.uniform(8, 55),
                              offer={"offer_code": "LOYALTY_CREDIT", "discount_pct": 0.05} if change > 0.1 and self.chance(0.5) else None)

    def _renewal(self, p, term_end, prior, change, outcome, churn, offer=None):
        self.add(m.RenewalOutcome(id=self.uid(), policy_id=p.id, customer_id=p.customer_id, term_end_date=term_end,
                                  prior_premium=_money(prior), offered_premium=_money(prior * (1 + change)), rate_change_pct=round(change * 100, 2),
                                  churn_score_at_offer=round(churn, 1), retention_offer=offer, outcome=outcome))

    # ------------------------------------------------------------------ claims
    CAUSES: dict[L, dict[LossCause, float]] = {
        L.PERSONAL_AUTO: {LossCause.COLLISION: 40, LossCause.COMPREHENSIVE: 14, LossCause.GLASS: 15, LossCause.THEFT: 6,
                          LossCause.VANDALISM: 5, LossCause.LIABILITY_BI: 20},
        L.HOMEOWNERS: {LossCause.WATER_DAMAGE: 35, LossCause.WIND_HAIL: 25, LossCause.FIRE: 7, LossCause.BURGLARY: 12,
                       LossCause.LIGHTNING: 8, LossCause.SLIP_AND_FALL: 8},
        L.RENTERS: {LossCause.BURGLARY: 5, LossCause.WATER_DAMAGE: 3, LossCause.FIRE: 2},
        L.COMMERCIAL_AUTO: {LossCause.COLLISION: 6, LossCause.LIABILITY_BI: 3, LossCause.GLASS: 1},
        L.BUSINESS_OWNERS: {LossCause.WATER_DAMAGE: 3, LossCause.FIRE: 1, LossCause.WIND_HAIL: 2, LossCause.BURGLARY: 2, LossCause.SLIP_AND_FALL: 2},
        L.COMMERCIAL_PROPERTY: {LossCause.WATER_DAMAGE: 3, LossCause.FIRE: 2, LossCause.WIND_HAIL: 2, LossCause.BURGLARY: 1},
        L.CYBER: {LossCause.CYBER_INCIDENT: 1},
        L.VALUABLE_ARTICLES: {LossCause.MYSTERIOUS_DISAPPEARANCE: 2, LossCause.BURGLARY: 1},
    }
    FREQ = {L.PERSONAL_AUTO: 0.42, L.HOMEOWNERS: 0.28, L.RENTERS: 0.08, L.COMMERCIAL_AUTO: 0.45, L.BUSINESS_OWNERS: 0.25,
            L.COMMERCIAL_PROPERTY: 0.25, L.CYBER: 0.08, L.VALUABLE_ARTICLES: 0.08}
    AMOUNTS = {LossCause.GLASS: (300, 1400), LossCause.COLLISION: (1500, 18000), LossCause.COMPREHENSIVE: (800, 9000),
               LossCause.THEFT: (4000, 40000), LossCause.VANDALISM: (500, 4000), LossCause.LIABILITY_BI: (4000, 60000),
               LossCause.WATER_DAMAGE: (2500, 40000), LossCause.FIRE: (8000, 150000), LossCause.WIND_HAIL: (4000, 30000),
               LossCause.BURGLARY: (1500, 15000), LossCause.LIGHTNING: (1500, 12000), LossCause.SLIP_AND_FALL: (3000, 40000),
               LossCause.CYBER_INCIDENT: (5000, 80000), LossCause.MYSTERIOUS_DISAPPEARANCE: (2000, 20000)}

    def deductible_for(self, p: m.Policy, cause: LossCause) -> float:
        codes = {LossCause.COLLISION: "COLL", LossCause.COMPREHENSIVE: "COMP", LossCause.GLASS: "COMP", LossCause.THEFT: "COMP",
                 LossCause.VANDALISM: "COMP"}
        if cause in (LossCause.LIABILITY_BI, LossCause.LIABILITY_PD, LossCause.SLIP_AND_FALL):
            return 0.0
        want = codes.get(cause)
        for cov in p.coverages:
            if (want and cov["code"] == want) or (not want and cov.get("deductible")):
                return float(cov.get("deductible") or 0)
        return 0.0

    def make_claim(self, p: m.Policy, *, cause: LossCause | None = None, loss_date: date | None = None, amount: float | None = None,
                   processed: bool | None = None, status: ClaimStatus | None = None, **over: Any) -> m.Claim:
        c = self._customer_by_id[p.customer_id]
        cause = cause or self.weighted(self.CAUSES[p.line_of_business])
        end = min(p.expiration_date - timedelta(days=1), self.as_of)
        loss_date = loss_date or (p.effective_date + timedelta(days=self.rng.randint(0, max(0, (end - p.effective_date).days))))
        reported = self.at(min(self.as_of, loss_date + timedelta(days=self.weighted({0: 5, 1: 4, 2: 2, 5: 1, 9: 0.4}))))
        if reported > self.now:
            reported = self.now - timedelta(hours=self.rng.randint(1, 8))
        lo, hi = self.AMOUNTS[cause]
        amount = amount if amount is not None else _money(self.rng.uniform(lo, hi) * self.rng.choice([0.6, 0.8, 1, 1]))
        injuries = cause in (LossCause.LIABILITY_BI, LossCause.SLIP_AND_FALL)
        parties = [{"name": c.display_name, "role": "INSURED", "phone": c.phone}]
        providers: list[str] = []
        if cause in (LossCause.COLLISION, LossCause.LIABILITY_BI):
            st, city, _z, area = self.geo(p.state)
            parties.append({"name": f"{self.pick(pools.FIRST_NAMES)} {self.pick(pools.LAST_NAMES)}", "role": "THIRD_PARTY",
                            "phone": self.phone(area), "injured": injuries, "carrier": self.pick(pools.PRIOR_CARRIERS)})
            providers.append(self.pick(self.providers[ProviderType.BODY_SHOP]).id)
            if self.chance(0.3):
                providers.append(self.pick(self.providers[ProviderType.TOWING]).id)
        if injuries:
            providers.append(self.pick(self.providers[self.pick([ProviderType.MEDICAL_CLINIC, ProviderType.CHIROPRACTOR])]).id)
        if cause in (LossCause.WATER_DAMAGE, LossCause.FIRE, LossCause.WIND_HAIL):
            providers.append(self.pick(self.providers[ProviderType.WATER_MITIGATION if cause is LossCause.WATER_DAMAGE else ProviderType.CONTRACTOR]).id)
        attorney = injuries and self.chance(0.25)
        if attorney:
            providers.append(self.pick(self.providers[ProviderType.ATTORNEY]).id)
        vin = None
        if p.line_of_business is L.PERSONAL_AUTO:
            vin = self.pick(p.insured_risks["vehicles"])["vin"]
        elif p.line_of_business is L.COMMERCIAL_AUTO:
            vin = self.pick(p.insured_risks["vehicles"])["vin"]
        narrative = self.pick(pools.LOSS_NARRATIVES.get(cause.value, ["Loss reported by insured."])).format(
            street=f"{self.pick(pools.STREETS)} {self.pick(pools.STREET_TYPES)}", city=c.city)
        deductible = self.deductible_for(p, cause)
        claim = m.Claim(
            id=self.uid(), claim_number=self.number("claim", on=reported.date()), policy_id=p.id, customer_id=c.id,
            line_of_business=p.line_of_business, loss_date=loss_date, reported_at=reported,
            report_channel=self.weighted({Channel.MOBILE_APP: 4, Channel.PORTAL: 3, Channel.PHONE: 3, Channel.EMAIL: 1}),
            loss_cause=cause, loss_description=narrative,
            loss_location={"address": c.address_line1, "city": c.city, "state": c.state, "zip": c.zip_code},
            involved_parties=parties, injuries_reported=injuries,
            injury_details="Neck and lower back pain; treated at clinic" if injuries else None,
            police_report_number=f"{c.state}-PD-{self.rng.randint(10**6, 10**7 - 1)}" if cause in (LossCause.THEFT, LossCause.LIABILITY_BI, LossCause.BURGLARY, LossCause.COLLISION) and self.chance(0.7) else None,
            vin=vin, attachments=[self.photo(loss_date) for _ in range(self.rng.randint(1, 4))], provider_ids=providers,
            attorney_represented=attorney, estimated_loss_amount=amount, deductible=deductible,
            reserve_amount=0.0, paid_amount=0.0, status=ClaimStatus.REGISTERED,
            subrogation_potential=cause is LossCause.COLLISION and len(parties) > 1 and self.chance(0.5),
        )
        for k, v in over.items():
            setattr(claim, k, v)
        age_days = (self.as_of - reported.date()).days
        processed = processed if processed is not None else not (age_days <= 4 and self.chance(0.6))
        if processed:
            self._triage(claim, p, age_days, status)
        self.claims.append(claim)
        self.add(claim)
        return claim

    def _triage(self, claim: m.Claim, p: m.Policy, age_days: int, status: ClaimStatus | None) -> None:
        amt = claim.estimated_loss_amount
        claim.coverage_validation_status = CoverageValidationStatus.IN_FORCE_COVERED
        claim.severity_level = rules.severity_for_amount(amt)
        stp_limit = rules.STP_MAX_AMOUNT["GLASS" if claim.loss_cause is LossCause.GLASS else
                                         "AUTO_PHYSICAL_DAMAGE" if p.line_of_business in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO) else "PROPERTY"]
        tenure_ok = (claim.loss_date - p.original_inception_date).days >= rules.STP_MIN_POLICY_TENURE_DAYS
        simple = not claim.injuries_reported and not claim.attorney_represented and amt <= stp_limit
        claim.complexity_tier = (ComplexityTier.SIMPLE if simple else ComplexityTier.COMPLEX if (claim.injuries_reported and claim.attorney_represented)
                                 or amt >= 25_000 else ComplexityTier.MODERATE)
        if amt >= 250_000:
            claim.complexity_tier = ComplexityTier.CATASTROPHIC
        claim.fraud_score = float(self.weighted({self.rng.randint(0, 18): 80, self.rng.randint(19, 29): 12, self.rng.randint(30, 55): 8}))
        claim.fraud_risk_classification = rules.fraud_class_for_score(claim.fraud_score)
        claim.stp_eligible = simple and tenure_ok and claim.fraud_risk_classification is FraudRiskClass.LOW
        claim.reserve_amount = _money(amt if claim.stp_eligible else max(amt * 1.2, 15_000 if claim.injuries_reported else 0))
        tier_rank = list(ComplexityTier).index(claim.complexity_tier)
        adjusters = [a for a in self.staff[StaffRole.ADJUSTER] if list(ComplexityTier).index(ComplexityTier(a.max_complexity)) >= tier_rank
                     and p.state in a.licensed_states] or self.staff[StaffRole.ADJUSTER]
        if not claim.stp_eligible:
            claim.assigned_adjuster_id = self.pick(adjusters).id
        if status is None:
            if claim.stp_eligible:
                status = ClaimStatus.STP_APPROVED if age_days < 30 else ClaimStatus.SETTLED
            elif age_days < 10:
                status = ClaimStatus.TRIAGED
            elif age_days < 45:
                status = self.weighted({ClaimStatus.IN_REVIEW: 6, ClaimStatus.SETTLED: 3})
            else:
                status = self.weighted({ClaimStatus.SETTLED: 8, ClaimStatus.CLOSED_NO_PAY: 1, ClaimStatus.CLOSED_DENIED: 0.5})
        claim.status = status
        if status in (ClaimStatus.SETTLED, ClaimStatus.STP_APPROVED):
            claim.paid_amount = _money(max(0.0, amt * self.rng.uniform(0.85, 1.02) - claim.deductible))
        if status in (ClaimStatus.SETTLED, ClaimStatus.CLOSED_NO_PAY, ClaimStatus.CLOSED_DENIED):
            claim.closed_at = claim.reported_at + timedelta(days=min(age_days, self.rng.randint(5, 60)))
            if claim.closed_at > self.now:
                claim.closed_at = self.now

    # ------------------------------------------------------------------ SIU
    def gen_siu(self) -> None:
        W, S = WatchlistEntityType, WatchlistSource
        ring = self.ring
        self.watch(W.PROVIDER, ring["clinic"].name, S.INTERNAL_SIU, "Billing pattern: identical soft-tissue treatment plans across unrelated claimants (SIU-24 ring investigation).", FraudRiskClass.HIGH)
        self.watch(W.ATTORNEY, ring["attorney"].name, S.INTERNAL_SIU, "Represents claimants in 6 confirmed staged-accident claims.", FraudRiskClass.HIGH)
        self.watch(W.PHONE, ring["clinic"].phone, S.INTERNAL_SIU, "Clinic intake line used as claimant contact number on multiple claims.", FraudRiskClass.MEDIUM)
        self.watch(W.PROPERTY_ADDRESS, "4410 Westheimer Road Suite 210, Houston TX", S.ISO_CLAIMSEARCH_MOCK, "Shared address for clinic and attorney office.", FraudRiskClass.MEDIUM)
        # background watchlist entities (not tied to seeded customers)
        for _ in range(26):
            st, city, _z, area = self.geo()
            et = self.weighted({W.PERSON: 4, W.VIN: 4, W.PHONE: 2, W.EMAIL: 1, W.TAX_ID: 1, W.PROPERTY_ADDRESS: 2})
            value = {W.PERSON: lambda: self.pick(pools.WATCHLIST_PERSONS), W.VIN: self.vin,
                     W.PHONE: lambda: self.phone(area), W.EMAIL: lambda: f"claims{self.rng.randint(100, 999)}@example.net",
                     W.TAX_ID: lambda: f"{self.rng.randint(10, 99)}-{self.rng.randint(1000000, 9999999)}",
                     W.PROPERTY_ADDRESS: lambda: f"{self.street_address()}, {city} {st}"}[et]()
            src = S.NICB_MOCK if et is W.VIN else self.weighted({S.INTERNAL_SIU: 3, S.ISO_CLAIMSEARCH_MOCK: 2, S.STATE_DOI_MOCK: 1})
            reason = {W.VIN: "NICB: reported stolen / prior total loss with salvage title", W.PERSON: "Prior confirmed fraud (staged loss)",
                      W.PHONE: "Contact number linked to multiple staged claims", W.EMAIL: "Email linked to synthetic identity claims",
                      W.TAX_ID: "Provider TIN associated with billing fraud indictment", W.PROPERTY_ADDRESS: "Prior arson-related fire loss"}[et]
            self.watch(et, value, src, reason, self.weighted({FraudRiskClass.MEDIUM: 2, FraudRiskClass.HIGH: 3, FraudRiskClass.CRITICAL: 1}))

    def watch(self, et, value, source, reason, level, ref: str | None = None) -> m.SIUWatchlistEntry:
        e = m.SIUWatchlistEntry(id=self.uid(), entity_type=et, entity_value=value, normalized_value=normalize(et, value), source=source,
                                reason=reason, risk_level=level, reference_case=ref, listed_on=self.days_ago(30, 900), active=True)
        self.add(e)
        return e

    def fraud_alert(self, claim: m.Claim, score: float, findings: list[dict], *, matches=(), network=(), status=FraudAlertStatus.CLOSED) -> m.FraudAlert:
        cls = rules.fraud_class_for_score(score)
        claim.fraud_score, claim.fraud_risk_classification = score, cls
        md = "\n".join([f"# SIU Referral - {claim.claim_number}", f"**Fraud score:** {score:.0f} ({cls.value})", "", "## Indicators"]
                       + [f"- **{f['indicator']}** (+{f['weight']}): {f['evidence']}" for f in findings])
        a = m.FraudAlert(id=self.uid(), claim_id=claim.id, fraud_score=score, classification=cls, anomaly_findings=findings,
                         watchlist_matches=list(matches), network_indicators=list(network), report_markdown=md, status=status,
                         generated_by="legacy_rules_engine")
        self.add(a)
        return a

    def siu_case(self, claim: m.Claim, alert: m.FraudAlert, disposition: SIUDisposition | None, notes: str | None = None) -> m.SIUCase:
        opened = claim.reported_at + timedelta(days=self.rng.randint(1, 5))
        case = m.SIUCase(id=self.uid(), case_number=self.number("siu_case", on=opened.date()), claim_id=claim.id, fraud_alert_id=alert.id,
                         investigator_id=self.pick(self.staff[StaffRole.SIU_INVESTIGATOR]).id,
                         status=SIUCaseStatus.CLOSED if disposition else SIUCaseStatus.INVESTIGATING, disposition=disposition,
                         disposition_notes=notes, amount_saved=claim.estimated_loss_amount if disposition is SIUDisposition.CONFIRMED_FRAUD else 0.0,
                         opened_at=opened, closed_at=min(self.now, opened + timedelta(days=self.rng.randint(20, 90))) if disposition else None)
        self.add(case)
        return case

    def gen_historical_siu(self) -> None:
        demo_ids = {c.id for c in self.customers if any(t.startswith("DEMO:") for t in c.tags)}
        candidates = [c for c in self.claims if c.status in (ClaimStatus.SETTLED, ClaimStatus.CLOSED_NO_PAY, ClaimStatus.IN_REVIEW)
                      and c.estimated_loss_amount > 3000 and not c.stp_eligible and c.customer_id not in demo_ids]
        self.rng.shuffle(candidates)
        plan = [SIUDisposition.FALSE_POSITIVE] * 6 + [SIUDisposition.CONFIRMED_FRAUD] * 3 + [SIUDisposition.INCONCLUSIVE] * 2 + [None]
        for claim, disp in zip(candidates, plan):
            findings = self.rng.sample([
                {"indicator": "LATE_REPORTING", "weight": 10, "evidence": "Reported 34 days after loss date", "citation": "CL-SIU §2.3"},
                {"indicator": "NARRATIVE_INCONSISTENCY", "weight": 15, "evidence": "Damage pattern inconsistent with described impact", "citation": "CL-SIU §3.1"},
                {"indicator": "FINANCIAL_DISTRESS", "weight": 10, "evidence": "Billing account past due at time of loss", "citation": "CL-SIU §2.4"},
                {"indicator": "RECENT_COVERAGE_INCREASE", "weight": 15, "evidence": "Coverage increased 41 days before loss", "citation": "CL-SIU §2.2"},
                {"indicator": "FREQUENT_CLAIMANT", "weight": 10, "evidence": "3 claims in 30 months", "citation": "CL-SIU §3.6"},
                {"indicator": "DUPLICATE_PHOTO_HASH", "weight": 25, "evidence": "Photo hash matches image on another claim", "citation": "CL-SIU §3.7"},
            ], k=3)
            score = float(min(100, sum(f["weight"] for f in findings) + self.rng.randint(5, 25)))
            alert = self.fraud_alert(claim, score, findings, status=FraudAlertStatus.CLOSED if disp else FraudAlertStatus.UNDER_INVESTIGATION)
            notes = {SIUDisposition.FALSE_POSITIVE: "Recorded statement and repair records consistent; indicators explained (claimant traveling). Hold released.",
                     SIUDisposition.CONFIRMED_FRAUD: "EUO revealed pre-existing damage; claim denied for material misrepresentation. Entities added to watchlist.",
                     SIUDisposition.INCONCLUSIVE: "Insufficient evidence; paid under reservation of rights."}.get(disp) if disp else None
            self.siu_case(claim, alert, disp, notes)
            if disp is SIUDisposition.CONFIRMED_FRAUD:
                claim.status, claim.paid_amount = ClaimStatus.CLOSED_DENIED, 0.0
                claim.closed_at = claim.closed_at or self.now
            elif disp is None:
                claim.status, claim.payment_hold, claim.closed_at, claim.paid_amount = ClaimStatus.SIU_INVESTIGATION, True, None, 0.0

    # ------------------------------------------------------------------ demo scenarios
    def gen_fraud_ring(self) -> None:
        ring, W = self.ring, WatchlistEntityType
        shared_phone = self.phone("713")
        dup_hash = hashlib.sha256(b"ring-duplicate-photo").hexdigest()
        people = ["Tony Vasquez", "Kendra Mills", "Andre Pickett", "Rosa Delgado", "Marcus Bell"]
        claims = []
        for i, offset in enumerate([300, 210, 140, 60, 2]):
            c = self.make_customer(state="TX", customer_since=self.days_ago(offset + 20, offset + 400) if i < 4 else self.as_of - timedelta(days=offset + 18))
            c.city, c.zip_code = "Houston", self.pick(["77002", "77019", "77056"])
            loss = self.as_of - timedelta(days=offset)
            eff = c.customer_since
            if i < 4:  # current term must contain the loss date and still be in force today
                eff = self.as_of - timedelta(days=self.rng.randint(offset, 364))
            p = self.make_policy(c, L.PERSONAL_AUTO, effective=eff, inception=c.customer_since, tier=PackageTier.RECOMMENDED, plan=PaymentPlan.MONTHLY,
                                 autopay=False, billing="grace" if i == 4 else "normal")
            claimant = {"name": people[i], "role": "CLAIMANT", "phone": shared_phone if i in (0, 2, 4) else self.phone("713"),
                        "injured": True, "address": "4410 Westheimer Rd Apt 12, Houston TX 77056" if i in (1, 4) else self.street_address()}
            attachments = [self.photo(loss), self.photo(loss, sha=dup_hash if i in (1, 4) else None)]
            claim = self.make_claim(
                p, cause=LossCause.LIABILITY_BI, loss_date=loss, amount=_money(self.rng.uniform(14_000, 32_000)), processed=i < 4,
                involved_parties=[{"name": c.display_name, "role": "INSURED", "phone": c.phone}, claimant],
                provider_ids=[ring["clinic"].id, ring["attorney"].id, ring["tow"].id, ring["body_shop"].id],
                attorney_represented=True, injuries_reported=True, attachments=attachments,
                loss_description="Low-speed rear-end collision at a Westheimer Rd intersection; claimant and two passengers report neck and back injuries, treated at Metro Spine & Rehab.",
            )
            claims.append(claim)
            c.tags = ["DEMO:FRAUD_RING"]
        # history: first two confirmed by SIU, third pending review
        for claim, disp in zip(claims[:2], [SIUDisposition.CONFIRMED_FRAUD, SIUDisposition.CONFIRMED_FRAUD]):
            alert = self.fraud_alert(claim, 72.0, [
                {"indicator": "PROVIDER_RING_CONCENTRATION", "weight": 15, "evidence": "Clinic + attorney combination on 3+ claims", "citation": "CL-SIU §3.5"},
                {"indicator": "ATTORNEY_AT_FNOL", "weight": 10, "evidence": "Attorney letter received at FNOL", "citation": "CL-SIU §3.2"},
                {"indicator": "WATCHLIST_PROVIDER", "weight": 25, "evidence": "Treating clinic on internal watchlist", "citation": "CL-SIU §3.3"},
                {"indicator": "SHARED_CONTACT_ACROSS_CLAIMS", "weight": 15, "evidence": "Claimant phone shared with another claim", "citation": "CL-SIU §3.4"},
            ])
            self.siu_case(claim, alert, disp, "Staged accident ring confirmed via EUO and phone records; referred to TX Insurance Fraud Unit.")
            claim.status, claim.paid_amount, claim.payment_hold = ClaimStatus.CLOSED_DENIED, 0.0, False
            claim.closed_at = claim.closed_at or self.now
        self.watch(W.PERSON, "Tony Vasquez", WatchlistSource.INTERNAL_SIU, "Claimant in confirmed staged-accident ring (two claims).",
                   FraudRiskClass.HIGH, ref=f"SIU-{(self.as_of.year - 1) % 100:02d}-RING")
        claims[2].status, claims[2].fraud_score, claims[2].fraud_risk_classification = ClaimStatus.SETTLED, 22.0, FraudRiskClass.LOW
        claims[3].status, claims[3].fraud_score, claims[3].fraud_risk_classification = ClaimStatus.IN_REVIEW, 41.0, FraudRiskClass.MEDIUM
        claims[3].closed_at = None
        claims[3].paid_amount = 0.0
        self.demo("FRAUD_RING_CLAIM", claim_number=claims[4].claim_number, policy_number=self.policies_by_customer[claims[4].customer_id][0].policy_number,
                  shared_phone=shared_phone, related_claims=",".join(cl.claim_number for cl in claims[:4]))

    def gen_demo_book(self) -> None:
        # Agent 2 - high churn renewal (single-line auto, +24%, complaint)
        c = self.make_customer(state="IL", customer_since=self.as_of - timedelta(days=365 * 2 + 30), credit_tier=CreditTier.GOOD,
                               engagement_score=21.0, preferred_channel=Channel.EMAIL, tags=["DEMO:HIGH_CHURN_RENEWAL"])
        eff = add_months(self.as_of + timedelta(days=88), -12)
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=eff, inception=c.customer_since, tier=PackageTier.RECOMMENDED,
                             plan=PaymentPlan.MONTHLY, autopay=False, renewal_change=0.24)
        self.make_claim(p, cause=LossCause.COLLISION, loss_date=eff + timedelta(days=120), amount=6200.0, processed=True)
        self.interaction(c, InteractionType.COMPLAINT, Channel.PHONE, Direction.INBOUND, "Unhappy with claim handling time",
                         "Customer frustrated that the collision repair took three weeks and rental ran out; mentioned getting quotes elsewhere.",
                         sentiment=-0.7, intent=CustomerIntent.COMPLAINT_ESCALATION, when=self.days_ago(10, 20), policy=p)
        self.demo("HIGH_CHURN_RENEWAL", customer_number=c.customer_number, policy_number=p.policy_number)

        # Agent 2 - low churn renewal (bundled 8 yrs, +3%)
        c = self.make_customer(state="OH", customer_since=self.as_of - timedelta(days=365 * 8 + 40), homeowner=True,
                               credit_tier=CreditTier.EXCELLENT, engagement_score=82.0, tags=["DEMO:LOW_CHURN_RENEWAL"])
        eff = add_months(self.as_of + timedelta(days=60), -12)
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=eff, inception=c.customer_since, multi=True, plan=PaymentPlan.MONTHLY,
                             autopay=True, renewal_change=0.03)
        self.make_policy(c, L.HOMEOWNERS, effective=eff, inception=c.customer_since, multi=True, plan=PaymentPlan.ANNUAL)
        self.demo("LOW_CHURN_RENEWAL", customer_number=c.customer_number, policy_number=p.policy_number)

        # Agent 4 - life event cross-sell (auto + renters, new home + new child)
        c = self.make_customer(state="NC", customer_since=self.as_of - timedelta(days=365 * 3), marital_status=MaritalStatus.MARRIED,
                               dependents=1, household_size=3, annual_income=138_000.0, homeowner=True,
                               date_of_birth=date(self.as_of.year - 34, 5, 14), tags=["DEMO:LIFE_EVENT_CROSS_SELL"],
                               life_events=[{"type": "NEW_HOME", "date": self.days_ago(6, 6).isoformat(), "source": "CRM_WEBHOOK"},
                                            {"type": "NEW_CHILD", "date": self.days_ago(40, 40).isoformat(), "source": "SERVICE_CHAT"}])
        p = self.make_policy(c, L.PERSONAL_AUTO, multi=True)
        self.make_policy(c, L.RENTERS, risk=self.renters_risk(c), multi=True)
        self.interaction(c, InteractionType.LIFE_EVENT, Channel.WEB_CHAT, Direction.INBOUND, "Closing on our first house",
                         "We just closed on a house in Raleigh and our daughter was born last month. What do we need to update?",
                         sentiment=0.6, intent=CustomerIntent.POLICY_INQUIRY, when=self.days_ago(6, 6), policy=p)
        self.demo("LIFE_EVENT_CROSS_SELL", customer_number=c.customer_number, policy_number=p.policy_number)

        # Agent 5 - billing grace period
        c = self.make_customer(state="GA", customer_since=self.as_of - timedelta(days=365 * 4 + 20), tags=["DEMO:BILLING_GRACE_PERIOD"])
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=self.as_of - timedelta(days=95), plan=PaymentPlan.MONTHLY, autopay=False,
                             billing="grace")
        self.demo("BILLING_GRACE_PERIOD", customer_number=c.customer_number, policy_number=p.policy_number,
                  billing_account_number=self.accounts[p.id].account_number)

        # Agent 6 - lapsed (cancelled for non-payment) policy
        c = self.make_customer(state="AZ", tags=["DEMO:LAPSED_POLICY"])
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=self.as_of - timedelta(days=150), status=PolicyStatus.CANCELLED)
        p.cancelled_at = self.at(self.as_of - timedelta(days=21))
        self.demo("LAPSED_POLICY", customer_number=c.customer_number, policy_number=p.policy_number,
                  cancelled_on=p.cancelled_at.date().isoformat())

        # Agents 7/8 - STP glass claim
        c = self.make_customer(state="WA", customer_since=self.as_of - timedelta(days=365 * 2 + 100), tags=["DEMO:STP_GLASS_CLAIM"])
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=self.as_of - timedelta(days=200), inception=c.customer_since)
        claim = self.make_claim(p, cause=LossCause.GLASS, loss_date=self.as_of - timedelta(days=1), amount=640.0, processed=False,
                                report_channel=Channel.MOBILE_APP, loss_description="Rock chip from a gravel truck on I-5 spread into a 10-inch crack across the windshield. No injuries.")
        self.demo("STP_GLASS_CLAIM", claim_number=claim.claim_number, policy_number=p.policy_number)

        # Agent 8 - early loss with recent coverage increase
        c = self.make_customer(state="FL", customer_since=self.as_of - timedelta(days=16), homeowner=False, tags=["DEMO:EARLY_LOSS_CLAIM"])
        risk = self.renters_risk(c)
        risk["coverage_c_personal_property"] = 75_000.0
        p = self.make_policy(c, L.RENTERS, risk=risk, effective=self.as_of - timedelta(days=16), inception=self.as_of - timedelta(days=16))
        p.endorsements = [{"type": "COVERAGE_INCREASE", "coverage": "COV_C", "from": 25000, "to": 75000,
                           "effective_date": (self.as_of - timedelta(days=9)).isoformat()}]
        claim = self.make_claim(p, cause=LossCause.WATER_DAMAGE, loss_date=self.as_of - timedelta(days=4), amount=18_400.0, processed=False,
                                loss_description="Upstairs neighbor's pipe burst; water ruined electronics, designer clothing and furniture in my apartment.")
        self.demo("EARLY_LOSS_CLAIM", claim_number=claim.claim_number, policy_number=p.policy_number)

        # Agent 8 - NICB VIN theft
        c = self.make_customer(state="CA", tags=["DEMO:NICB_VIN_THEFT_CLAIM"])
        p = self.make_policy(c, L.PERSONAL_AUTO, effective=self.as_of - timedelta(days=75))
        vin = p.insured_risks["vehicles"][0]["vin"]
        self.watch(WatchlistEntityType.VIN, vin, WatchlistSource.NICB_MOCK, "NICB: prior total loss (flood) in another state; title washing suspected.", FraudRiskClass.HIGH)
        claim = self.make_claim(p, cause=LossCause.THEFT, loss_date=self.as_of - timedelta(days=3), amount=float(p.insured_risks["vehicles"][0]["value"]),
                                processed=False, vin=vin, loss_description="Vehicle stolen overnight from street parking; only one key available, police report filed.")
        self.demo("NICB_VIN_THEFT_CLAIM", claim_number=claim.claim_number, policy_number=p.policy_number, vin=vin)

    # ------------------------------------------------------------------ acquisition pipeline
    def lead_from(self, *, state: str | None = None, customer: m.Customer | None = None, lob: L | None = None,
                  status: LeadStatus = LeadStatus.NEW, intent: str = "mixed", **over: Any) -> m.Lead:
        if customer:
            st, city, z, area = customer.state, customer.city, customer.zip_code, customer.phone[:3]
            first, last = customer.first_name or "Owner", customer.last_name or "Unknown"
        elif state in pools.UNLICENSED_GEO:
            city, z, area = pools.UNLICENSED_GEO[state]
            st, first, last = state, self.pick(pools.FIRST_NAMES), self.pick(pools.LAST_NAMES)
        else:
            st, city, z, area = self.geo(state)
            first, last = self.pick(pools.FIRST_NAMES), self.pick(pools.LAST_NAMES)
        lob = lob or self.weighted({L.PERSONAL_AUTO: 40, L.HOMEOWNERS: 22, L.RENTERS: 10, L.UMBRELLA: 5, L.TERM_LIFE: 8,
                                    L.BUSINESS_OWNERS: 7, L.CYBER: 3, L.COMMERCIAL_AUTO: 3, L.VALUABLE_ARTICLES: 2})
        source = LeadSource.CRM if customer else self.weighted({LeadSource.WEB_QUOTE_FUNNEL: 35, LeadSource.AGGREGATOR: 30,
                                                                 LeadSource.MARKETING_CAMPAIGN: 20, LeadSource.REFERRAL: 15})
        hi = intent == "high" or (intent == "mixed" and self.chance(0.3))
        lo = intent == "low" or (intent == "mixed" and not hi and self.chance(0.4))
        signals = {
            "pages_viewed": self.rng.randint(8, 25) if hi else self.rng.randint(0, 3) if lo else self.rng.randint(2, 9),
            "quote_started": hi or (not lo and self.chance(0.4)), "quote_completed": hi and self.chance(0.6),
            "time_on_site_sec": self.rng.randint(420, 1500) if hi else self.rng.randint(0, 90) if lo else self.rng.randint(60, 400),
            "return_visits_7d": self.rng.randint(2, 6) if hi else 0 if lo else self.rng.randint(0, 2),
            "email_opens_30d": self.rng.randint(0, 6), "email_clicks_30d": self.rng.randint(0, 3),
            "device": self.pick(["mobile", "desktop", "tablet"]), "requested_callback": hi and self.chance(0.5),
        }
        lead = m.Lead(
            id=self.uid(), lead_number=self.number("lead"), customer_id=customer.id if customer else None, first_name=first, last_name=last,
            business_name=customer.business_name if customer else (f"{last} {self.pick(['Consulting', 'Builders', 'Studio', 'Outfitters'])}" if lob in (L.BUSINESS_OWNERS, L.COMMERCIAL_AUTO) else None),
            email=customer.email if customer else f"{first.lower()}.{last.lower()}.{self._seq['lead'] % 997}@example.com",
            phone=customer.phone if customer else self.phone(area),
            date_of_birth=customer.date_of_birth if customer else date(self.as_of.year - self.rng.randint(21, 70), self.rng.randint(1, 12), self.rng.randint(1, 28)),
            state=st, zip_code=z, product_interest=lob, source=source,
            campaign_code=self.pick(pools.CAMPAIGNS) if source is LeadSource.MARKETING_CAMPAIGN else None,
            digital_signals=signals, current_carrier=self.pick(pools.PRIOR_CARRIERS) if self.chance(0.7) else None,
            current_premium=_money(self.rng.uniform(900, 3200)) if self.chance(0.6) else None, status=status,
            captured_at=self.at(self.days_ago(0, 45)),
        )
        for k, v in over.items():
            setattr(lead, k, v)
        if status is not LeadStatus.NEW:
            score = 82.0 if hi else 30.0 if lo else 60.0
            score += self.rng.uniform(-6, 8)
            lead.qualification_score = round(score, 1)
            lead.conversion_probability = round(min(0.9, score / 130), 3)
            lead.lead_tier = LeadTier.INELIGIBLE if status is LeadStatus.INELIGIBLE else (
                LeadTier.HOT if score >= rules.LEAD_HOT_THRESHOLD else LeadTier.WARM if score >= rules.LEAD_WARM_THRESHOLD else LeadTier.NURTURE)
            if status in (LeadStatus.ASSIGNED, LeadStatus.CONVERTED, LeadStatus.QUALIFIED, LeadStatus.LOST):
                reps = [r for r in self.staff[StaffRole.SALES_REP] if st in r.licensed_states] or self.staff[StaffRole.SALES_REP]
                lead.assigned_rep_id = self.pick(reps).id
        self.leads.append(lead)
        self.add(lead)
        return lead

    def gen_leads(self) -> None:
        # demo leads
        hot = self.lead_from(state="TX", lob=L.PERSONAL_AUTO, intent="high", first_name="Priya", last_name="Raman", email="priya.raman@example.com",
                             source=LeadSource.WEB_QUOTE_FUNNEL, current_carrier="Summit General", current_premium=2140.0,
                             notes="Requested callback after completing quote; 2 vehicles, clean record.")
        hot.digital_signals.update({"quote_started": True, "quote_completed": True, "return_visits_7d": 4, "requested_callback": True})
        self.demo("HOT_LEAD", lead_number=hot.lead_number)
        inel = self.lead_from(state="NV", lob=L.HOMEOWNERS, intent="mixed")
        self.demo("INELIGIBLE_LEAD", lead_number=inel.lead_number)
        bad = self.lead_from(state="OH", lob=L.RENTERS, intent="low", email="not-an-email", phone="12345")
        self.demo("INVALID_CONTACT_LEAD", lead_number=bad.lead_number)
        # cross-sell leads from existing customers
        for c in self.rng.sample([c for c in self.customers if c.customer_type is CustomerType.INDIVIDUAL], 30):
            have = {p.line_of_business for p in self.policies_by_customer.get(c.id, [])}
            options = [lob for lob in (L.HOMEOWNERS, L.UMBRELLA, L.TERM_LIFE, L.PERSONAL_AUTO, L.VALUABLE_ARTICLES) if lob not in have]
            if c.state == "CA" and L.HOMEOWNERS in options:
                options.remove(L.HOMEOWNERS)
            if options:
                self.lead_from(customer=c, lob=self.pick(options), status=self.weighted({LeadStatus.NEW: 5, LeadStatus.ASSIGNED: 2, LeadStatus.CONVERTED: 1}))
        # prospects
        for _ in range(self.cfg.leads - 33):
            state = self.pick(list(pools.UNLICENSED_GEO)) if self.chance(0.06) else None
            status = self.weighted({LeadStatus.NEW: 55, LeadStatus.QUALIFIED: 8, LeadStatus.ASSIGNED: 12, LeadStatus.NURTURE: 12,
                                    LeadStatus.CONVERTED: 6, LeadStatus.LOST: 4, LeadStatus.INELIGIBLE: 3})
            if state and status is not LeadStatus.NEW:
                status = LeadStatus.INELIGIBLE
            lead = self.lead_from(state=state, status=status)
            if lead.product_interest is L.HOMEOWNERS and lead.state == "CA" and status is not LeadStatus.NEW:
                lead.status, lead.lead_tier = LeadStatus.INELIGIBLE, LeadTier.INELIGIBLE

    def gen_submissions(self) -> None:
        uws = self.staff[StaffRole.UNDERWRITER]
        lead_pool = [ld for ld in self.leads if ld.status in (LeadStatus.QUALIFIED, LeadStatus.ASSIGNED, LeadStatus.CONVERTED)
                     and ld.state in rules.LICENSED_STATES]
        plan = ([SubmissionStatus.RECEIVED] * 26 + [SubmissionStatus.IN_REVIEW] * 9 + [SubmissionStatus.REFERRED] * 9
                + [SubmissionStatus.DECLINED] * 7 + [SubmissionStatus.APPROVED] * 10 + [SubmissionStatus.QUOTED] * 15)
        plan = plan[: self.cfg.submissions - 6]
        for st in plan:
            lead = lead_pool.pop() if lead_pool and self.chance(0.6) else None
            self.make_submission(st, lead=lead, uws=uws)
        # demo submissions
        sub = self.make_submission(SubmissionStatus.RECEIVED, uws=uws, lob=L.HOMEOWNERS, state="GA", profile="clean")
        self.demo("CLEAN_HOME_SUBMISSION", submission_number=sub.submission_number)
        sub = self.make_submission(SubmissionStatus.RECEIVED, uws=uws, lob=L.HOMEOWNERS, state="CO", profile="decline",
                                   risk_over={"wildfire_score": 86, "roof_type": "WOOD_SHAKE", "vacancy_days": 0, "roof_age_years": 9})
        self.demo("WILDFIRE_DECLINE_SUBMISSION", submission_number=sub.submission_number)
        sub = self.make_submission(SubmissionStatus.RECEIVED, uws=uws, lob=L.PERSONAL_AUTO, state="PA", profile="refer")
        self.demo("REFER_AUTO_SUBMISSION", submission_number=sub.submission_number)
        sub = self.make_submission(SubmissionStatus.RECEIVED, uws=uws, lob=L.BUSINESS_OWNERS, state="CO", profile="decline", klass="CANNABIS")
        self.demo("CANNABIS_BOP_SUBMISSION", submission_number=sub.submission_number)
        for key, mismatch in (("BOUND_QUOTE_READY", False), ("BOUND_QUOTE_MISMATCH", True)):
            sub = self.make_submission(SubmissionStatus.QUOTED, uws=uws, lob=L.PERSONAL_AUTO, state="TX", profile="clean",
                                       bind="pending_mismatch" if mismatch else "pending")
            bound = next(q for q in self._last_quotes if q.status is QuoteStatus.BOUND)
            self.demo(key, submission_number=sub.submission_number, quote_number=bound.quote_number)

    def make_submission(self, status: SubmissionStatus, *, uws, lead: m.Lead | None = None, lob: L | None = None, state: str | None = None,
                        profile: str | None = None, risk_over: dict | None = None, klass: str | None = None, bind: str = "auto") -> m.Submission:
        lob = lob or (lead.product_interest if lead else self.weighted({L.PERSONAL_AUTO: 35, L.HOMEOWNERS: 25, L.RENTERS: 6, L.BUSINESS_OWNERS: 12,
                                                                       L.COMMERCIAL_PROPERTY: 5, L.COMMERCIAL_AUTO: 6, L.UMBRELLA: 4, L.TERM_LIFE: 4, L.CYBER: 3}))
        commercial = lob in (L.BUSINESS_OWNERS, L.COMMERCIAL_PROPERTY, L.COMMERCIAL_AUTO)
        if lob is L.HOMEOWNERS and (state == "CA" or (lead and lead.state == "CA")):
            lob = L.RENTERS
        if lob is L.COMMERCIAL_AUTO and (state in ("NY", "FL") or (lead and lead.state in ("NY", "FL"))):
            lob = L.BUSINESS_OWNERS
        if lead and lead.customer_id:
            c = self._customer_by_id[lead.customer_id]
        else:
            st = state or (lead.state if lead else None)
            if lob is L.HOMEOWNERS and st is None:
                st = self.pick([s for s in rules.LICENSED_STATES if s != "CA"])
            if lob is L.COMMERCIAL_AUTO and st is None:
                st = self.pick([s for s in rules.LICENSED_STATES if s not in ("NY", "FL")])
            ck = klass or self.pick(["OFFICE", "RETAIL", "PROFESSIONAL_SERVICES", "WHOLESALE", "ARTISAN_CONTRACTOR", "MEDICAL_OFFICE"])
            c = self.make_customer(state=st, business=commercial, customer_since=self.as_of, homeowner=lob is L.HOMEOWNERS,
                                   tags=["PROSPECT"] + ([f"CLASS:{ck}"] if commercial else []))
            if commercial:
                c.business_name = pools.BUSINESS_CLASSES[ck][0][0] if klass else c.business_name
            if lead:
                lead.customer_id = c.id
                c.first_name, c.last_name = lead.first_name, lead.last_name
        if profile is None:
            profile = {SubmissionStatus.REFERRED: "refer", SubmissionStatus.DECLINED: "decline"}.get(
                status, self.weighted({"clean": 60, "refer": 25, "decline": 15}) if status in (SubmissionStatus.RECEIVED, SubmissionStatus.IN_REVIEW) else "clean")
        if lob in (L.BUSINESS_OWNERS, L.COMMERCIAL_PROPERTY):
            k = klass or {"clean": None, "refer": self.pick(["RESTAURANT", "AUTO_REPAIR"]), "decline": self.pick(["CANNABIS", "NIGHTCLUB"])}[profile]
            risk = self.commercial_property_risk(c, lob, klass=k)
        else:
            risk = self.risk_for(c, lob, profile=profile)
        if risk_over:
            risk.update(risk_over)
        if lob is L.PERSONAL_AUTO and profile == "decline":
            risk["drivers"][0]["dui_5y"] = True
        losses = []
        n_losses = {"clean": self.weighted({0: 7, 1: 2}), "refer": self.rng.randint(1, 3), "decline": self.rng.randint(0, 3)}[profile]
        for _ in range(n_losses):
            cause = self.pick(list(self.CAUSES.get(lob, {LossCause.COLLISION: 1})))
            losses.append({"date": self.days_ago(200, 1700).isoformat(), "cause": cause.value,
                           "amount": _money(self.rng.uniform(*self.AMOUNTS[cause]) * 0.5), "status": "CLOSED"})
        received = self.at(self.days_ago(0, 12) if status in (SubmissionStatus.RECEIVED, SubmissionStatus.IN_REVIEW) else self.days_ago(8, 40))
        if received > self.now:
            received = self.now - timedelta(hours=2)
        broker = self.pick(pools.BROKERS) if self.chance(0.4) or commercial else None
        ext = {"wildfire_score": risk.get("wildfire_score", pools.WILDFIRE_CITIES.get(c.city, 10)), "flood_zone": risk.get("flood_zone", "X"),
               "crime_index": self.rng.randint(15, 85), "hail_risk": self.rng.randint(5, 80) if c.state in ("TX", "CO", "OH", "IL") else self.rng.randint(0, 30),
               "credit_based_insurance_score": {CreditTier.EXCELLENT: 820, CreditTier.GOOD: 740, CreditTier.FAIR: 660, CreditTier.POOR: 560}[c.credit_tier] + self.rng.randint(-25, 25),
               "clue_losses_5y": len(losses), "source": "HazardHub-Mock / LexisNexis-Mock"}
        if lob is L.PERSONAL_AUTO:
            ext["mvr_points"] = sum(d["violations_3y"] * 2 + d["at_fault_accidents_3y"] * 3 + (8 if d["dui_5y"] else 0) for d in risk["drivers"])
        sub = m.Submission(
            id=self.uid(), submission_number=self.number("submission", on=received.date()), lead_id=lead.id if lead else None, customer_id=c.id,
            line_of_business=lob, channel=SubmissionChannel.BROKER if broker else SubmissionChannel.DIRECT,
            broker_name=broker[0] if broker else None, broker_email=broker[1] if broker else None, state=c.state, risk_details=risk,
            requested_coverages=[{"code": cov.code, "limit": cov.limits.get(PackageTier.RECOMMENDED)} for cov in get_product(lob).coverages if cov.included(PackageTier.RECOMMENDED)],
            loss_history=losses, external_risk_data=ext, requested_effective_date=self.as_of + timedelta(days=self.rng.randint(5, 40)),
            status=status, priority=Priority.HIGH if broker and commercial else Priority.NORMAL, received_at=received,
            sla_due_at=submission_sla_due(received, lob),
            assigned_underwriter_id=self.pick([u for u in uws if (lob.value in u.specialties)] or uws).id if status is not SubmissionStatus.RECEIVED else None,
        )
        self.add(sub)
        self._last_quotes = []
        if status in (SubmissionStatus.REFERRED, SubmissionStatus.DECLINED, SubmissionStatus.APPROVED, SubmissionStatus.QUOTED):
            dec = self.make_uw_decision(sub, c, profile, status)
            if status in (SubmissionStatus.APPROVED, SubmissionStatus.QUOTED):
                self.make_quotes(sub, c, dec, status, bind)
        return sub

    def make_uw_decision(self, sub: m.Submission, c: m.Customer, profile: str, status: SubmissionStatus) -> m.UnderwritingDecision:
        lob = sub.line_of_business
        doc = {L.PERSONAL_AUTO: "UW-PA", L.HOMEOWNERS: "UW-HO", L.RENTERS: "UW-HO", L.VALUABLE_ARTICLES: "UW-HO", L.UMBRELLA: "UW-PA"}.get(lob, "UW-CL")
        if status is SubmissionStatus.DECLINED:
            decision, fit, cites = UWDecisionType.DECLINE, AppetiteFit.OUT_OF_APPETITE, [f"{doc} §4.1", "UW-GEN §6"]
            rationale = "Risk falls outside underwriting appetite per cited guideline; declination letter drafted and signed off by underwriter."
        elif status is SubmissionStatus.REFERRED:
            decision, fit, cites = UWDecisionType.REFER, AppetiteFit.CONDITIONAL_REFER, [f"{doc} §3.1", "UW-GEN §5.1"]
            rationale = "Referral required: additional information requested from broker/applicant before a decision can be made."
        else:
            with_cond = self.chance(0.3)
            decision = UWDecisionType.APPROVE_WITH_CONDITIONS if with_cond else UWDecisionType.APPROVE
            fit, cites = AppetiteFit.IN_APPETITE, [f"{doc} §2.1", "UW-GEN §2.1"]
            rationale = "Risk is within appetite and auto-approval authority; rated at standard tier." + (" Conditions apply." if with_cond else "")
        risk_score = {"clean": self.rng.uniform(12, 40), "refer": self.rng.uniform(45, 68), "decline": self.rng.uniform(72, 95)}[profile]
        rated = {t.value: self.price(c, lob, sub.risk_details, tier=t, plan=PaymentPlan.MONTHLY).total_premium for t in PackageTier} \
            if decision in (UWDecisionType.APPROVE, UWDecisionType.APPROVE_WITH_CONDITIONS) else {}
        min_ded = {}
        if lob is L.PERSONAL_AUTO:
            min_ded = {"COLL": 500.0, "COMP": 250.0}
        elif lob in (L.HOMEOWNERS, L.COMMERCIAL_PROPERTY, L.BUSINESS_OWNERS):
            min_ded = {"COV_A": 1000.0} if lob is L.HOMEOWNERS else {}
        conditions = ["Signed flood exclusion acknowledgement"] if sub.risk_details.get("flood_zone") in ("A", "AE", "V", "VE") else []
        if decision is UWDecisionType.APPROVE_WITH_CONDITIONS:
            conditions.append(self.pick(["Interior inspection within 30 days", "Monitored alarm installation within 60 days",
                                         "MFA enabled on all remote access within 60 days", "ACV roof settlement endorsement"]))
        terms = {
            "approved_package_tiers": [t.value for t in PackageTier], "min_deductibles": min_ded,
            "required_endorsements": ["HO-ROOF-ACV"] if "ACV roof" in " ".join(conditions) else [],
            "rated_premiums": rated, "premium_tolerance_pct": 5.0,
        } if rated else {}
        uw = next((s for s in self.staff[StaffRole.UNDERWRITER] if s.id == sub.assigned_underwriter_id), self.staff[StaffRole.UNDERWRITER][0])
        dec = m.UnderwritingDecision(
            id=self.uid(), submission_id=sub.id, decision=decision, appetite_fit=fit,
            risk_tier=RiskTier.PREFERRED if risk_score < 25 else RiskTier.STANDARD if risk_score < 60 else RiskTier.NON_STANDARD,
            risk_score=round(risk_score, 1), approved_terms=terms, conditions=conditions, cited_guidelines=cites, rationale=rationale,
            letter_draft=(f"Dear {sub.broker_name or c.display_name},\n\nThank you for submission {sub.submission_number}. "
                          + ("We are unable to offer coverage because the risk is outside our underwriting guidelines." if decision is UWDecisionType.DECLINE
                             else "To complete our review, please provide the additional information listed below.")) if decision in (UWDecisionType.DECLINE, UWDecisionType.REFER) else None,
            decided_by=uw.id, decided_at=sub.received_at + timedelta(hours=self.rng.randint(4, 40)), is_final=True,
        )
        self.add(dec)
        return dec

    def make_quotes(self, sub: m.Submission, c: m.Customer, dec: m.UnderwritingDecision, status: SubmissionStatus, bind: str) -> None:
        plan = PaymentPlan.MONTHLY
        eff = sub.requested_effective_date
        created = dec.decided_at + timedelta(hours=2)
        bound_tier = None
        if status is SubmissionStatus.QUOTED:
            if bind in ("pending", "pending_mismatch"):
                bound_tier = PackageTier.RECOMMENDED
            elif self.chance(0.6):
                bound_tier = self.weighted({PackageTier.BASIC: 2, PackageTier.RECOMMENDED: 5, PackageTier.PREMIER: 2})
        issue_policy = bound_tier is not None and bind == "auto"
        if issue_policy:
            eff = created.date() + timedelta(days=self.rng.randint(1, 10))
            eff = min(eff, self.as_of)
        for tier in PackageTier:
            deds = {"COLL": 250.0} if (bind == "pending_mismatch" and tier is bound_tier) else None
            pb = self.price(c, sub.line_of_business, sub.risk_details, tier=tier, plan=plan, deductibles=deds)
            if status is SubmissionStatus.APPROVED:
                qstatus = QuoteStatus.PRESENTED
            elif bound_tier is None:
                qstatus = QuoteStatus.EXPIRED if self.chance(0.4) else QuoteStatus.PRESENTED
            else:
                qstatus = QuoteStatus.BOUND if tier is bound_tier else QuoteStatus.DECLINED
            q = m.Quote(id=self.uid(), quote_number=self.number("quote", on=created.date()), submission_id=sub.id, uw_decision_id=dec.id,
                        customer_id=c.id, line_of_business=sub.line_of_business, state=c.state, package_tier=tier, risk_tier=pb.risk_tier,
                        coverages=self.coverages_json(pb), premium_breakdown=pb.model_dump(mode="json"), total_premium=pb.total_premium,
                        payment_plan=plan, effective_date=eff, expiration_date=add_months(eff, 12),
                        valid_until=(created.date() + timedelta(days=30)), status=qstatus, producer_id=self.pick(self.staff[StaffRole.SALES_REP]).id,
                        bound_at=self.at(created.date() + timedelta(days=1)) if qstatus is QuoteStatus.BOUND else None,
                        conversion_likelihood=round(self.rng.uniform(0.2, 0.75), 3),
                        endorsements=list(dec.approved_terms.get("required_endorsements", [])))
            if q.bound_at and q.bound_at > self.now:
                q.bound_at = self.now - timedelta(hours=1)
            self._last_quotes.append(q)
            self.add(q)
            if qstatus is QuoteStatus.BOUND and issue_policy:
                c.tags = [t for t in c.tags if t != "PROSPECT"] + ["NEW_BUSINESS"]
                self.make_policy(c, sub.line_of_business, risk=sub.risk_details, effective=eff, inception=eff, tier=tier, plan=plan,
                                 autopay=False, quote=q, pb=pb)
                sub.status = SubmissionStatus.QUOTED

    # ------------------------------------------------------------------ CRM
    def interaction(self, c: m.Customer, itype: InteractionType, channel: Channel, direction: Direction, subject: str, content: str, *,
                    sentiment: float | None = None, intent: CustomerIntent | None = None, when: date | None = None, policy: m.Policy | None = None,
                    claim: m.Claim | None = None, handled_by: str | None = None) -> m.CRMInteraction:
        it = m.CRMInteraction(id=self.uid(), customer_id=c.id, policy_id=policy.id if policy else None, claim_id=claim.id if claim else None,
                              channel=channel, direction=direction, interaction_type=itype, subject=subject, content=content,
                              sentiment=sentiment, intent=intent, handled_by=handled_by,
                              occurred_at=self.at(when or self.days_ago(1, 365)), meta={})
        self.add(it)
        return it

    def gen_crm(self) -> None:
        specialists = self.staff[StaffRole.SERVICE_SPECIALIST]
        inquiries = [
            (CustomerIntent.POLICY_INQUIRY, "Question about coverage", "Does my policy cover a rental car if mine is in the shop?", 0.1),
            (CustomerIntent.BILLING_ISSUE, "Payment question", "My autopay didn't go through this month, can you send me a payment link?", -0.2),
            (CustomerIntent.ENDORSEMENT_REQUEST, "Update mailing address", "I moved across town, please update my address on file.", 0.2),
            (CustomerIntent.ENDORSEMENT_REQUEST, "Change mortgagee", "We refinanced, the new lender is Bluebird Mortgage Co.", 0.1),
            (CustomerIntent.CLAIM_STATUS, "Claim status", "Any update on my claim? The body shop is waiting for approval.", -0.3),
            (CustomerIntent.ENDORSEMENT_REQUEST, "Add a vehicle", "I bought a 2024 Honda CR-V yesterday and need to add it.", 0.4),
            (CustomerIntent.COMPLAINT_ESCALATION, "Premium increase complaint", "Why did my premium go up so much? I haven't had any accidents.", -0.6),
        ]
        for c in self.customers:
            pols = self.policies_by_customer.get(c.id, [])
            for p in pols:
                self.interaction(c, InteractionType.WELCOME, Channel.EMAIL, Direction.OUTBOUND, f"Welcome to InsureOS - policy {p.policy_number}",
                                 "Your policy documents and digital ID cards are ready in the customer portal.",
                                 when=(p.issued_at.date() if p.issued_at else p.effective_date), policy=p, handled_by="system")
                if p.renewal_premium is not None and (p.expiration_date - self.as_of).days < 30:
                    self.interaction(c, InteractionType.RENEWAL_NOTICE, Channel.EMAIL, Direction.OUTBOUND, f"Your renewal for {p.policy_number}",
                                     f"Your renewal premium is ${p.renewal_premium:,.2f} effective {p.expiration_date.isoformat()}.",
                                     when=self.days_ago(0, 3), policy=p, handled_by="system")
                acct = self.accounts.get(p.id)
                if acct and acct.status in (BillingStatus.GRACE_PERIOD, BillingStatus.PAST_DUE):
                    self.interaction(c, InteractionType.PAYMENT_REMINDER, Channel.SMS, Direction.OUTBOUND, "Payment past due",
                                     f"Your payment of ${acct.past_due_amount:,.2f} is past due. Pay by {acct.grace_period_end} to keep coverage active.",
                                     when=self.days_ago(0, 4), policy=p, handled_by="system")
            for _ in range(self.rng.randint(0, 3)):
                intent, subj, text, sent = self.pick(inquiries)
                self.interaction(c, InteractionType.COMPLAINT if intent is CustomerIntent.COMPLAINT_ESCALATION else InteractionType.INQUIRY,
                                 self.weighted({Channel.PHONE: 3, Channel.WEB_CHAT: 3, Channel.EMAIL: 2, Channel.VOICE: 1}), Direction.INBOUND,
                                 subj, text, sentiment=round(sent + self.rng.uniform(-0.2, 0.2), 2), intent=intent,
                                 policy=self.pick(pols) if pols else None, handled_by=self.pick(specialists).id)
            for ev in c.life_events:
                if not any(t == "DEMO:LIFE_EVENT_CROSS_SELL" for t in c.tags):
                    self.interaction(c, InteractionType.LIFE_EVENT, Channel.PORTAL, Direction.INBOUND, f"Life event: {ev['type'].replace('_', ' ').title()}",
                                     f"Customer reported life event {ev['type']} via {ev['source']}.", sentiment=0.4,
                                     when=date.fromisoformat(ev["date"]))
            if self.chance(0.25):
                self.interaction(c, InteractionType.CAMPAIGN, Channel.EMAIL, Direction.OUTBOUND, "Bundle and save up to 12%",
                                 "Add home or renters coverage to your auto policy and save with our multi-policy discount.",
                                 when=self.days_ago(5, 200), handled_by="marketing")
        for claim in self.claims:
            c = self._customer_by_id[claim.customer_id]
            self.interaction(c, InteractionType.CLAIM_UPDATE, Channel.EMAIL, Direction.OUTBOUND, f"Claim {claim.claim_number} received",
                             "We've received your claim. An adjuster will contact you within one business day.",
                             when=claim.reported_at.date(), claim=claim, handled_by="system")
        for lead in self.leads:
            if lead.status is not LeadStatus.NEW and not lead.customer_id:
                self.add(m.CRMInteraction(id=self.uid(), lead_id=lead.id, channel=Channel.PHONE, direction=Direction.OUTBOUND,
                                          interaction_type=InteractionType.QUOTE_FOLLOW_UP, subject="Intro call",
                                          content="Discussed coverage needs and current carrier.", sentiment=0.2,
                                          handled_by=lead.assigned_rep_id, occurred_at=lead.captured_at + timedelta(hours=3), meta={}))

    def gen_service_cases(self) -> None:
        specialists = self.staff[StaffRole.SERVICE_SPECIALIST]
        templates = [
            (CustomerIntent.BILLING_ISSUE, "Customer disputes late fee charged after autopay failure.", ServiceCaseStatus.RESOLVED, "Late fee waived per SV-BIL §4.3."),
            (CustomerIntent.ENDORSEMENT_REQUEST, "Add teen driver to auto policy.", ServiceCaseStatus.ESCALATED, None),
            (CustomerIntent.COMPLAINT_ESCALATION, "Customer upset about claim delay and adjuster unresponsiveness.", ServiceCaseStatus.ESCALATED, None),
            (CustomerIntent.POLICY_INQUIRY, "Requested copy of declarations page for mortgage closing.", ServiceCaseStatus.RESOLVED, "Evidence of insurance emailed."),
            (CustomerIntent.CLAIM_STATUS, "Asked for rental extension while vehicle is at body shop.", ServiceCaseStatus.OPEN, None),
            (CustomerIntent.ENDORSEMENT_REQUEST, "Change deductible from 500 to 1000 on collision.", ServiceCaseStatus.RESOLVED, "Processed; premium reduced."),
        ]
        for c in self.rng.sample([c for c in self.customers if self.policies_by_customer.get(c.id)], 60):
            intent, summary, status, resolution = self.pick(templates)
            p = self.pick(self.policies_by_customer[c.id])
            opened = self.at(self.days_ago(0, 120))
            self.add(m.ServiceCase(
                id=self.uid(), case_number=self.number("service_case"), customer_id=c.id, policy_id=p.id,
                channel=self.weighted({Channel.WEB_CHAT: 4, Channel.PHONE: 3, Channel.EMAIL: 2, Channel.VOICE: 1}), intent=intent, status=status,
                priority=Priority.HIGH if status is ServiceCaseStatus.ESCALATED else Priority.NORMAL, summary=summary,
                transcript=[{"role": "customer", "text": summary}, {"role": "agent", "text": "Thanks for reaching out - let me look into that for you."}],
                sentiment=-0.5 if intent is CustomerIntent.COMPLAINT_ESCALATION else round(self.rng.uniform(-0.2, 0.5), 2),
                assigned_to=self.pick(specialists).id if status is not ServiceCaseStatus.RESOLVED else None, resolution=resolution,
                opened_at=opened, resolved_at=opened + timedelta(hours=self.rng.randint(1, 72)) if status is ServiceCaseStatus.RESOLVED else None))

    def gen_notifications(self) -> None:
        for p in self.policies:
            if p.issued_at is None:
                continue
            c = self._customer_by_id[p.customer_id]
            self.add(m.Notification(id=self.uid(), idempotency_key=f"welcome:{p.id}:EMAIL", customer_id=c.id, policy_id=p.id, channel=Channel.EMAIL,
                                    template="WELCOME_KIT", recipient=c.email, subject=f"Welcome! Your policy {p.policy_number} is active",
                                    body="Your welcome kit, declarations and ID cards are attached. Access your portal anytime.",
                                    status=NotificationStatus.SENT, sent_at=p.issued_at))
        for claim in self.claims:
            if claim.status is ClaimStatus.REGISTERED:
                continue  # acknowledgement is Agent 6's job for unprocessed demo/new claims
            c = self._customer_by_id[claim.customer_id]
            self.add(m.Notification(id=self.uid(), idempotency_key=f"claim_ack:{claim.id}:EMAIL", customer_id=c.id, claim_id=claim.id,
                                    channel=Channel.EMAIL, template="CLAIM_ACK", recipient=c.email, subject=f"We received claim {claim.claim_number}",
                                    body="We're sorry this happened. Your claim is registered and an adjuster will contact you shortly.",
                                    status=NotificationStatus.SENT, sent_at=claim.reported_at + timedelta(minutes=4)))

    # ------------------------------------------------------------------ market benchmarks
    def gen_benchmarks(self) -> None:
        ref_customer = m.Customer(id="ref", customer_number="REF", customer_type=CustomerType.INDIVIDUAL, first_name="Ref", last_name="Erence",
                                  email="ref@example.com", phone="0000000000", address_line1="1 Ref St", city="Ref", state="TX", zip_code="75201",
                                  credit_tier=CreditTier.GOOD, customer_since=self.as_of, date_of_birth=date(self.as_of.year - 40, 1, 1),
                                  marital_status=MaritalStatus.MARRIED, dependents=0, tags=["CLASS:RETAIL"])
        ref_auto = {"lob": "PERSONAL_AUTO", "garaging_zip": "00000", "drivers": [{"name": "Ref", "age": 40, "years_licensed": 22}],
                    "vehicles": [{"vin": "1HGCM82633A004352", "year": self.as_of.year - 3, "make": "Toyota", "model": "Camry", "value": 24000, "annual_mileage": 12000}]}
        ref_home = {"lob": "HOMEOWNERS", "property_address": "Ref", "year_built": 2000, "construction": "FRAME", "square_feet": 2100,
                    "roof_type": "ASPHALT_SHINGLE", "roof_age_years": 8, "protection_class": 4, "coverage_a_dwelling": 400000,
                    "distance_to_coast_miles": 50, "wildfire_score": 15}
        ref_rent = {"lob": "RENTERS", "property_address": "Ref", "coverage_c_personal_property": 30000}
        ref_bop = {"lob": "BUSINESS_OWNERS", "business_name": "Ref", "business_class": "RETAIL", "naics_code": "448140", "annual_revenue": 1_200_000,
                   "employees": 10, "years_in_business": 8, "property_address": "Ref", "building_value": 0, "business_personal_property": 200000,
                   "construction": "JOISTED_MASONRY", "year_built": 1995, "protection_class": 4}
        tiers = {RiskTier.PREFERRED: (CreditTier.EXCELLENT, 0), RiskTier.STANDARD: (CreditTier.GOOD, 0), RiskTier.NON_STANDARD: (CreditTier.POOR, 2)}
        for lob, risk in ((L.PERSONAL_AUTO, ref_auto), (L.HOMEOWNERS, ref_home), (L.RENTERS, ref_rent), (L.BUSINESS_OWNERS, ref_bop)):
            for st in get_product(lob).eligible_states:
                ref_customer.state, ref_customer.zip_code = st, pools.GEO[st][0][1][0]
                for rt, (credit, losses) in tiers.items():
                    ref_customer.credit_tier = credit
                    base = self.price(ref_customer, lob, risk, tier=PackageTier.RECOMMENDED, plan=PaymentPlan.ANNUAL, prior_losses=losses).total_premium
                    for carrier, rel in pools.CARRIERS.items():
                        avg = _money(base * rel * self.rng.uniform(0.94, 1.06))
                        self.add(m.CompetitorBenchmark(id=self.uid(), line_of_business=lob, state=st, risk_tier=rt, carrier_name=carrier,
                                                       avg_annual_premium=avg, low_premium=_money(avg * 0.8), high_premium=_money(avg * 1.28),
                                                       market_share_pct=round(self.rng.uniform(4, 18), 2), as_of_date=self.as_of - timedelta(days=30)))

    # ------------------------------------------------------------------ orchestration
    def generate(self) -> SeedResult:
        self.gen_products()
        self.gen_staff()
        self.gen_providers()
        self.gen_book()
        self.gen_demo_book()
        self.gen_claims_for_book_only()
        self.gen_fraud_ring()
        self.gen_historical_siu()
        self.gen_siu()
        self.gen_renewal_history()
        self.gen_leads()
        self.gen_submissions()
        self.gen_crm()
        self.gen_service_cases()
        self.gen_notifications()
        self.gen_benchmarks()
        self.out.sequences = dict(self._seq)
        return self.out

    def gen_claims_for_book_only(self) -> None:
        demo_ids = {c.id for c in self.customers if any(t.startswith("DEMO:") for t in c.tags)}
        for p in list(self.policies):
            if p.customer_id in demo_ids or p.status is PolicyStatus.CANCELLED or p.line_of_business not in self.CAUSES:
                continue
            n = 0
            while self.chance(self.FREQ[p.line_of_business] if n == 0 else 0.12) and n < 3:
                n += 1
                self.make_claim(p)
