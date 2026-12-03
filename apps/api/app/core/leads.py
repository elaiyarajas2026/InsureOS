"""Lead eligibility screen and conversion-propensity scoring (UW-GEN §2-§3).

Pure functions over a lead snapshot so they can be unit-tested and reused by the API and Agent 10.

Qualification score (0-100) = intent (max 45) + fit (max 25) + source quality (max 20) + timing (max 10).
Conversion probability is a calibrated logistic transform of the score (≈50% at a score of 62).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.core import rules
from app.schemas.enums import LeadSource, LeadTier, LineOfBusiness

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PERSONAL_LINES = {LineOfBusiness.PERSONAL_AUTO, LineOfBusiness.HOMEOWNERS, LineOfBusiness.RENTERS,
                  LineOfBusiness.UMBRELLA, LineOfBusiness.TERM_LIFE, LineOfBusiness.VALUABLE_ARTICLES}
SOURCE_POINTS = {LeadSource.REFERRAL: 20, LeadSource.CRM: 20, LeadSource.WEB_QUOTE_FUNNEL: 14,
                 LeadSource.MARKETING_CAMPAIGN: 10, LeadSource.AGGREGATOR: 8}
EXCLUDED_KEYWORDS = {"cannabis", "marijuana", "dispensary", "fireworks", "nightclub", "demolition", "explosive",
                     "crypto mining", "crypto-mining", "livery", "limousine for hire", "vacant"}
FOLLOW_UP_SLA_MINUTES = {LeadTier.HOT: 15, LeadTier.WARM: 240}


@dataclass
class LeadSnapshot:
    lead_number: str
    state: str
    product_interest: LineOfBusiness
    source: LeadSource
    email: str | None = None
    phone: str | None = None
    date_of_birth: date | None = None
    digital_signals: dict[str, Any] = field(default_factory=dict)
    current_carrier: str | None = None
    current_premium: float | None = None
    notes: str | None = None
    business_name: str | None = None
    existing_customer: bool = False
    captured_at: datetime | None = None


@dataclass
class Check:
    rule: str
    citation_ref: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "citation": self.citation_ref, "passed": self.passed, "detail": self.detail}


@dataclass
class Eligibility:
    eligible: bool
    checks: list[Check]

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    @property
    def state_related(self) -> bool:
        return any(c.citation_ref in ("UW-GEN §2.1", "UW-GEN §2.2") for c in self.failed)


@dataclass
class LeadScore:
    score: float
    probability: float
    tier: LeadTier
    components: dict[str, float]
    signals: list[str]
    missing_data: list[str]
    follow_up_sla_minutes: int | None


def valid_email(email: str | None) -> bool:
    return bool(email and EMAIL_RE.match(email.strip()))


def valid_phone(phone: str | None) -> bool:
    digits = re.sub(r"\D", "", phone or "")
    return len(digits) == 10 or (len(digits) == 11 and digits.startswith("1"))


def age_on(dob: date, today: date) -> int:
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def check_eligibility(lead: LeadSnapshot, today: date | None = None) -> Eligibility:
    today = today or date.today()
    checks = [Check("Lead is in an admitted state", "UW-GEN §2.1", lead.state in rules.LICENSED_STATES,
                    f"state {lead.state}")]
    allowed = rules.LOB_STATE_RESTRICTIONS.get(lead.product_interest)
    if allowed is not None:
        checks.append(Check(f"{lead.product_interest} is offered in the state", "UW-GEN §2.2", lead.state in allowed,
                            f"{lead.product_interest} in {lead.state}"))
    email_ok, phone_ok = valid_email(lead.email), valid_phone(lead.phone)
    checks.append(Check("At least one valid contact method", "UW-GEN §3.1", email_ok or phone_ok,
                        f"email {'valid' if email_ok else 'invalid/missing'}, phone {'valid' if phone_ok else 'invalid/missing'}"))
    if lead.product_interest in PERSONAL_LINES and lead.date_of_birth:
        age = age_on(lead.date_of_birth, today)
        checks.append(Check("Personal lines applicant is at least 18", "UW-GEN §3.2", age >= rules.LEAD_MIN_AGE,
                            f"applicant age {age}"))
    text = " ".join(filter(None, [lead.notes, lead.business_name])).lower()
    hit = sorted(k for k in EXCLUDED_KEYWORDS if k in text)
    checks.append(Check("Stated interest is not an excluded risk", "UW-GEN §3.3", not hit,
                        f"excluded-risk keywords: {hit}" if hit else "no excluded-risk indicators"))
    return Eligibility(eligible=all(c.passed for c in checks), checks=checks)


def conversion_probability(score: float) -> float:
    return round(0.05 + 0.85 / (1 + math.exp(-(score - 62) / 9)), 4)


def tier_for(score: float) -> LeadTier:
    if score >= rules.LEAD_HOT_THRESHOLD:
        return LeadTier.HOT
    if score >= rules.LEAD_WARM_THRESHOLD:
        return LeadTier.WARM
    return LeadTier.NURTURE


def score_lead(lead: LeadSnapshot, eligibility: Eligibility, now: datetime | None = None) -> LeadScore:
    s = lead.digital_signals or {}
    signals: list[str] = []
    missing: list[str] = []
    if not s:
        missing.append("digital_signals")

    intent = 0.0
    if s.get("quote_started"):
        intent += 10
        signals.append("started an online quote")
    if s.get("quote_completed"):
        intent += 12
        signals.append("completed the online quote")
    visits = int(s.get("return_visits_7d") or 0)
    if visits:
        intent += min(9, 3 * visits)
        signals.append(f"{visits} return visit(s) in 7 days")
    tos = int(s.get("time_on_site_sec") or 0)
    intent += 8 if tos >= 600 else 5 if tos >= 180 else 2 if tos >= 60 else 0
    if tos >= 180:
        signals.append(f"{tos // 60} min on site")
    pages = int(s.get("pages_viewed") or 0)
    intent += 4 if pages >= 8 else 2 if pages >= 3 else 0
    if s.get("requested_callback"):
        intent += 6
        signals.append("requested a callback")
    clicks = int(s.get("email_clicks_30d") or 0)
    if clicks:
        intent += min(3, clicks)
        signals.append(f"{clicks} email click(s) in 30 days")
    intent = min(45.0, intent)

    fit = 0.0
    if eligibility.eligible:
        fit += 10
    if lead.existing_customer:
        fit += 8
        signals.append("existing customer (bundle opportunity)")
    if lead.current_carrier:
        fit += 4
        signals.append(f"currently insured with {lead.current_carrier}")
    else:
        missing.append("current_carrier")
    if lead.current_premium:
        fit += 3
    if lead.date_of_birth is None and lead.product_interest in PERSONAL_LINES:
        missing.append("date_of_birth")
    fit = min(25.0, fit)

    source = float(SOURCE_POINTS.get(lead.source, 8))

    timing = 0.0
    if lead.captured_at is not None:
        now = now or datetime.now()
        hours = max(0.0, (now - lead.captured_at).total_seconds() / 3600)
        timing = 10 if hours <= 24 else 6 if hours <= 72 else 3 if hours <= 168 else 0

    score = round(intent + fit + source + timing, 1)
    tier = tier_for(score) if eligibility.eligible else LeadTier.INELIGIBLE
    prob = conversion_probability(score) if eligibility.eligible else 0.0
    return LeadScore(score=score, probability=prob, tier=tier,
                     components={"intent": intent, "fit": fit, "source": source, "timing": timing},
                     signals=signals, missing_data=missing, follow_up_sla_minutes=FOLLOW_UP_SLA_MINUTES.get(tier))
