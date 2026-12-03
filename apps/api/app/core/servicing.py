"""Customer-service rules (Agent 5): intent/sentiment signals, endorsement eligibility (SV-END) and billing relief (SV-BIL).

Everything here is deterministic and side-effect free. The agent may use an LLM to *read* a free-text message,
but whether a change is self-service, referred or rejected - and what it costs - is decided by these functions,
each returning the rule it applied so the decision is citable.
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core import rules
from app.schemas.enums import CustomerIntent, LifeEventType, LineOfBusiness

L = LineOfBusiness

# ----------------------------------------------------------------------------- SV-END constants
ENDORSEMENT_ADDITIONAL_PREMIUM_LIMIT = 500.0      # SV-END §2.4
BACKDATE_MAX_DAYS = 30                            # SV-END §2.2
FUTURE_DATE_MAX_DAYS = 60                         # SV-END §2.2
VEHICLE_MAX_VALUE = 100_000.0                     # SV-END §3.3
MAX_VEHICLES = 5                                  # SV-END §3.3
DRIVER_MIN_AGE, DRIVER_MAX_AGE = 21, 75           # SV-END §3.4
AUTO_DEDUCTIBLE_OPTIONS = (250.0, 500.0, 1000.0, 2500.0)          # SV-END §3.5
PROPERTY_DEDUCTIBLE_OPTIONS = AUTO_DEDUCTIBLE_OPTIONS + (5000.0,)
PROPERTY_LINES = (L.HOMEOWNERS, L.RENTERS)
NO_NSF_LOOKBACK_MONTHS = 6                        # SV-BIL §3.3
PAYMENT_LINK_TTL_HOURS = 72                       # SV-BIL §3.4

EndorsementType = Literal["ADDRESS_CHANGE", "MORTGAGEE_CHANGE", "VEHICLE_CHANGE", "DRIVER_CHANGE", "DEDUCTIBLE_CHANGE", "OTHER"]

# ----------------------------------------------------------------------------- message signals
_INTENT_PATTERNS: dict[CustomerIntent, list[tuple[str, float]]] = {
    CustomerIntent.COMPLAINT_ESCALATION: [
        (r"\bcomplain|\bcomplaint|unacceptable|ridiculous|terrible|awful|worst|furious|disgusted|frustrat", 2.5),
        (r"\bmanager\b|\bsupervisor\b|speak (?:to|with) (?:a )?(?:human|person|someone)", 2.0),
        (r"\bcancel(?:l?ing|l?ed)? (?:my )?(?:policy|coverage|insurance)\b|\bswitch(?:ing)? (?:carriers|insurers|companies)", 2.0),
        (r"department of insurance|\battorney\b|\blawyer\b|\bsue\b", 3.0),
        (r"\bquotes? elsewhere\b|\b(?:will|going to|gonna) cancel\b|\bswitching\b|\bleaving\b", 2.0),
        (r"\btook (?:\w+ )?(?:weeks|months)\b|\bstill waiting\b|\bno one (?:called|responded)|\bnever (?:called|responded)", 1.5),
    ],
    CustomerIntent.BILLING_ISSUE: [
        (r"\bpay(?:ment|ing)?\b|\bbill(?:ing|ed)?\b|\binvoice|past due|overdue|late fee|\bnsf\b|\bautopay|\bcharge[ds]?\b", 2.0),
        (r"more time|extension|grace period|can'?t pay|cannot pay|payday|\bwaive|\brefund|\bpayment link", 2.5),
    ],
    CustomerIntent.ENDORSEMENT_REQUEST: [
        (r"\b(?:add|remove|replace|swap|change|update)\b.{0,40}\b(?:vehicle|car|truck|suv|driver|address|deductible|lienholder|mortgagee|lender)", 3.0),
        (r"\bnew address\b|\bmoved to\b|\bmoving to\b|\bnew (?:lienholder|mortgagee|lender)\b|\brefinanc", 2.5),
        (r"\b(?:raise|increase|lower|decrease)\b.{0,30}\bdeductible", 3.0),
        (r"\b(?:add|replace|swap)\b.{0,20}\b(?:19[5-9]\d|20[0-3]\d)\s+[a-z]+|\bvin\b", 2.5),
    ],
    CustomerIntent.CLAIM_STATUS: [
        (r"\bclaim\b.{0,30}\b(?:status|update|progress|adjuster|check|payment)|status of (?:my )?claim|\bmy claim\b|\bCLM-", 3.0),
        (r"\badjuster\b|\brepair shop\b|\bsettlement\b", 1.5),
    ],
    CustomerIntent.POLICY_INQUIRY: [
        (r"\bwhat(?:'s| is)\b.{0,30}\b(?:deductible|limit|coverage|covered|premium)|\bam i covered\b|\bdoes my policy\b", 2.5),
        (r"\bid card|proof of insurance|evidence of insurance|declarations|\bdec page|\brenew(?:al|s)?\b|\bexpir", 2.0),
        (r"\bquestion\b|\bwondering\b|\bhow (?:do|does|much)\b", 1.0),
    ],
}

LIFE_EVENT_PATTERNS: dict[LifeEventType, str] = {
    LifeEventType.MARRIAGE: r"\bgot married\b|\bjust married\b|\bour wedding\b|\bmy (?:new )?(?:husband|wife|spouse)\b|\bengaged\b",
    LifeEventType.NEW_HOME: r"\bbought (?:a|our|my first) (?:house|home|condo)|\bclos(?:ed|ing) on (?:a|our|the|my) (?:new )?(?:house|home)|\bnew home\b|\bfirst house\b|\bhome ?owner now\b",
    LifeEventType.NEW_CHILD: r"\bbaby\b|\bnewborn\b|\bwas born\b|\bpregnan|\bexpecting\b|\bnew (?:son|daughter|child)\b",
    LifeEventType.NEW_VEHICLE: r"\bbought (?:a|my|our) (?:new |used )?(?:car|truck|suv|vehicle)|\bnew (?:car|truck|suv|vehicle)\b|\bjust (?:leased|financed)\b",
    LifeEventType.RELOCATION: r"\bmov(?:ed|ing) to\b|\brelocat",
    LifeEventType.RETIREMENT: r"\bretir(?:ed|ing|ement)\b",
    LifeEventType.NEW_BUSINESS: r"\bstart(?:ed|ing) (?:a|my|our) (?:own )?(?:business|company|llc)|\bside business\b|\bopened (?:a|my) (?:shop|store|bakery|studio)",
    LifeEventType.TEEN_DRIVER: r"\b(?:son|daughter|teen|kid)\b.{0,40}\b(?:license|permit|learning to drive|started driving)",
}
NEW_LOSS_PATTERN = (r"\b(?:i|we|my \w+) (?:was|were|got)? ?(?:in an? )?(?:accident|crash|collision)\b|\brear[- ]ended\b|\bhit (?:by|a)\b"
                    r"|\b(?:was|were|got) stolen\b|\bbroke(?:n)? into\b|\bbreak[- ]in\b|\bburglar|\bfire\b|\bflood(?:ed|ing)?\b"
                    r"|\bwater damage\b|\bpipe burst|\bburst pipe|\bhail damage|\btree fell|\broof (?:leak|damage)|\bcracked windshield")
CANCELLATION_PATTERN = (r"\bcancel\b|\bcancell?ing\b|\bswitch(?:ing)? (?:to|carriers|insurers)\b|\bquotes? elsewhere\b"
                        r"|\bcheaper (?:quote|rate|elsewhere)\b|\bshopping around\b|\bnot renew|\bleave (?:you|insureos)\b")
_NEGATIVE = (r"\bangry|\bupset|\bfrustrat|\bterrible|\bawful|\bworst|\bunacceptable|\bridiculous|\bdisappoint|\bfurious"
             r"|\bhorrible|\bnever again|\bwaste|\bstill waiting|\bno one (?:called|responded)|\bignored")
_POSITIVE = r"\bthank|\bgreat\b|\bappreciate|\bhappy|\bexcited|\blove\b|\bwonderful|\bawesome|\bperfect"


class MessageSignals(BaseModel):
    intent: CustomerIntent
    intent_scores: dict[str, float]
    confidence: float
    sentiment: float = Field(ge=-1, le=1)
    life_events: list[LifeEventType]
    new_loss: bool
    cancellation_risk: bool
    secondary_signals: list[Literal["LIFE_EVENT", "NEW_LOSS", "CANCELLATION_RISK"]]


def sentiment_score(text: str) -> float:
    t = text.lower()
    neg = len(re.findall(_NEGATIVE, t))
    pos = len(re.findall(_POSITIVE, t))
    excl = min(text.count("!"), 3) * 0.05
    raw = 0.35 * pos - 0.4 * neg - (excl if neg else 0)
    return round(max(-1.0, min(1.0, raw)), 2)


def analyze_message(text: str) -> MessageSignals:
    """Classify the primary intent and detect secondary signals (life events, new loss, cancellation risk)."""
    t = text.lower()
    scores = {i.value: round(sum(w for p, w in pats if re.search(p, t)), 2) for i, pats in _INTENT_PATTERNS.items()}
    sentiment = sentiment_score(text)
    if sentiment <= -0.5:
        scores[CustomerIntent.COMPLAINT_ESCALATION.value] += 1.5
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (top, top_s), (_, second_s) = ranked[0], ranked[1]
    life = [e for e, p in LIFE_EVENT_PATTERNS.items() if re.search(p, t)]
    loss = bool(re.search(NEW_LOSS_PATTERN, t))
    if top_s == 0 and loss:
        intent, conf = CustomerIntent.CLAIM_STATUS, 0.86  # a new loss: claims intake (FNOL) owns the follow-up
    elif top_s == 0 and life:
        intent, conf = CustomerIntent.POLICY_INQUIRY, 0.84  # life-event news: answer + route to cross-sell
    elif top_s == 0:
        intent, conf = CustomerIntent.POLICY_INQUIRY, 0.55  # nothing recognisable: a human should read it
    else:
        intent = CustomerIntent(top)
        conf = 0.6 + 0.35 * (top_s - second_s) / top_s
    if LifeEventType.NEW_HOME in life and LifeEventType.RELOCATION in life:
        life.remove(LifeEventType.RELOCATION)  # buying a home already implies the move
    new_loss = loss and not re.search(r"\bclaim\b.{0,30}\b(?:status|update|progress)|status of (?:my )?claim|\bCLM-", text, re.I)
    cancel = bool(re.search(CANCELLATION_PATTERN, t))
    signals: list[Any] = []
    if life:
        signals.append("LIFE_EVENT")
    if new_loss:
        signals.append("NEW_LOSS")
    if cancel:
        signals.append("CANCELLATION_RISK")
    return MessageSignals(intent=intent, intent_scores=scores, confidence=round(min(conf, 0.97), 2), sentiment=sentiment,
                          life_events=life, new_loss=new_loss, cancellation_risk=cancel, secondary_signals=signals)


# ----------------------------------------------------------------------------- endorsement requests
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddressChange(_Strict):
    line1: str
    city: str
    state: str = Field(min_length=2, max_length=2)
    zip_code: str = Field(pattern=r"^\d{5}$")


class InterestChange(_Strict):
    action: Literal["ADD", "REPLACE", "REMOVE"] = "REPLACE"
    interest_type: Literal["MORTGAGEE", "LIENHOLDER"]
    name: str | None = None
    vin: str | None = None


class VehicleChange(_Strict):
    action: Literal["ADD", "REPLACE"] = "ADD"
    replaces_vin: str | None = None
    vin: str | None = None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    value: float | None = None
    body_type: Literal["SEDAN", "SUV", "TRUCK", "COUPE", "MINIVAN", "EV", "SPORTS"] = "SEDAN"
    usage: Literal["PLEASURE", "COMMUTE", "BUSINESS", "RIDESHARE"] = "COMMUTE"
    annual_mileage: int = 10_000
    salvage_title: bool = False
    lienholder: str | None = None


class DriverChange(_Strict):
    action: Literal["ADD", "REMOVE"] = "ADD"
    name: str | None = None
    age: int | None = None
    relationship: Literal["NAMED_INSURED", "SPOUSE", "CHILD", "OTHER"] = "OTHER"
    years_licensed: int | None = None
    at_fault_accidents_3y: int = 0
    violations_3y: int = 0
    major_violation: bool = False
    removal_confirmed: bool = False


class DeductibleChange(_Strict):
    coverage_code: str
    new_deductible: float


class EndorsementRequest(_Strict):
    """Structured reading of a customer's change request (LLM- or rule-extracted; validated before use)."""
    endorsement_type: EndorsementType
    effective_date: date | None = None
    address: AddressChange | None = None
    interest: InterestChange | None = None
    vehicle: VehicleChange | None = None
    driver: DriverChange | None = None
    deductible: DeductibleChange | None = None
    description: str = ""


_STATE_ZIP = re.compile(r"([0-9]+ [^,\n]+?),\s*([A-Za-z .'-]+?),\s*([A-Z]{2})\s+(\d{5})")
_VIN = re.compile(r"\b([A-HJ-NPR-Z0-9]{17})\b")
_MONEY = re.compile(r"\$\s?([0-9][0-9,]*(?:\.\d{2})?)\s*(k\b)?", re.I)
_YMM = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\s+([A-Z][A-Za-z-]+)\s+([A-Z0-9][A-Za-z0-9-]+)")
_NAMED = re.compile(r"(?:named|called|name is|son|daughter|wife|husband|spouse|driver|nephew|niece)\s+([A-Z][a-z]+(?: [A-Z][a-z]+)?)")
_AGE = re.compile(r"\b(?:age|aged)\s*(\d{2})\b|\b(\d{2})[- ](?:years?|yrs?)[- ]old\b|\bwho is (\d{2})\b|,\s*(\d{2})\s*[,.)]")
_DED_COV = {"collision": "COLL", "comprehensive": "COMP", "comp": "COMP", "dwelling": "COV_A", "home": "COV_A",
            "property": "COV_A", "personal property": "COV_C", "contents": "COV_C"}


def _money(text: str) -> float | None:
    m = _MONEY.search(text)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    return v * 1000 if m.group(2) else v


def _effective(text: str, today: date) -> date | None:
    t = text.lower()
    if m := re.search(r"\b(\d{4}-\d{2}-\d{2})\b", t):
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            return None
    if "yesterday" in t:
        return today - timedelta(days=1)
    if m := re.search(r"\b(\d{1,2}) days ago\b", t):
        return today - timedelta(days=int(m.group(1)))
    if "tomorrow" in t:
        return today + timedelta(days=1)
    return None


def extract_endorsement(text: str, lob: LineOfBusiness | None, today: date) -> EndorsementRequest:
    """Rule-based extraction used as the deterministic fallback (and the mock LLM) for change requests."""
    t = text.lower()
    eff = _effective(text, today)
    if re.search(r"deductible", t):
        cov = next((code for word, code in _DED_COV.items() if word in t), None)
        if cov is None:
            cov = "COLL" if lob in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO) else "COV_C" if lob is L.RENTERS else "COV_A"
        amt = _money(text) or next((float(x) for x in re.findall(r"\b(250|500|1000|1,000|2500|2,500|5000|5,000)\b", text)
                                    if x), None)
        if amt is not None:
            return EndorsementRequest(endorsement_type="DEDUCTIBLE_CHANGE", effective_date=eff,
                                      deductible=DeductibleChange(coverage_code=cov, new_deductible=float(str(amt).replace(",", ""))),
                                      description=f"change {cov} deductible to ${amt:,.0f}")
    if re.search(r"lienholder|mortgagee|lender|refinanc|loan (?:is|was) (?:paid|with)|paid off", t):
        itype = "MORTGAGEE" if lob in PROPERTY_LINES or "mortgage" in t else "LIENHOLDER"
        action = "REMOVE" if re.search(r"paid off|remove", t) else "REPLACE"
        name = None
        if m := re.search(r"(?:to|with|is now|new (?:lienholder|mortgagee|lender) is)\s+([A-Z][\w&.'-]*(?: [A-Z&][\w&.'-]*){0,5})", text):
            name = m.group(1).rstrip(".")
        vin = (_VIN.search(text.upper()) or [None, None])[1] if itype == "LIENHOLDER" else None
        return EndorsementRequest(endorsement_type="MORTGAGEE_CHANGE", effective_date=eff,
                                  interest=InterestChange(action=action, interest_type=itype, name=name, vin=vin),
                                  description=f"{action.lower()} {itype.lower()}" + (f" {name}" if name else ""))
    if re.search(r"\bdriver\b|\bson\b|\bdaughter\b|\bspouse\b|\bhusband\b|\bwife\b", t) and re.search(r"\badd\b|\bremove\b|\btake off\b", t):
        action = "REMOVE" if re.search(r"\bremove\b|\btake off\b", t) else "ADD"
        age = None
        if m := _AGE.search(text):
            age = int(next(g for g in m.groups() if g))
        name = (m.group(1) if (m := _NAMED.search(text)) else None)
        rel = "CHILD" if re.search(r"\bson\b|\bdaughter\b", t) else "SPOUSE" if re.search(r"spouse|husband|wife", t) else "OTHER"
        major = bool(re.search(r"\bdui\b|\bdwi\b|reckless|suspend", t))
        acc = 1 if re.search(r"at[- ]fault|accident", t) and action == "ADD" else 0
        tickets = len(re.findall(r"\bticket|\bspeeding|\bviolation", t))
        return EndorsementRequest(endorsement_type="DRIVER_CHANGE", effective_date=eff,
                                  driver=DriverChange(action=action, name=name, age=age, relationship=rel,
                                                      at_fault_accidents_3y=acc, violations_3y=tickets, major_violation=major,
                                                      removal_confirmed=bool(re.search(r"moved out|own (?:policy|insurance)|no longer (?:lives|drives)", t))),
                                  description=f"{action.lower()} driver" + (f" {name}" if name else ""))
    if (re.search(r"\b(?:vehicle|car|truck|suv|van)\b", t) or _YMM.search(text)) and re.search(r"\badd\b|\breplace\b|\bswap\b|\bbought\b|\btrade", t):
        action = "REPLACE" if re.search(r"replace|swap|trade", t) else "ADD"
        ymm = _YMM.search(text)
        vins = _VIN.findall(text.upper())
        body = next((b for b, p in (("TRUCK", r"\btruck|pickup"), ("SUV", r"\bsuv\b"), ("MINIVAN", r"minivan"),
                                    ("EV", r"\bev\b|electric|tesla"), ("SPORTS", r"sports car")) if re.search(p, t)), "SEDAN")
        lien = m.group(1).rstrip(".") if (m := re.search(r"financed (?:with|through)\s+([A-Z][\w&.'-]*(?: [A-Z&][\w&.'-]*){0,4})", text)) else None
        return EndorsementRequest(endorsement_type="VEHICLE_CHANGE", effective_date=eff,
                                  vehicle=VehicleChange(action=action, vin=vins[-1] if vins else None,
                                                        replaces_vin=vins[0] if action == "REPLACE" and len(vins) > 1 else None,
                                                        year=int(ymm.group(1)) if ymm else None, make=ymm.group(2) if ymm else None,
                                                        model=ymm.group(3) if ymm else None, value=_money(text), body_type=body,
                                                        salvage_title=bool(re.search(r"salvage|rebuilt title", t)), lienholder=lien),
                                  description=f"{action.lower()} vehicle" + (f" {ymm.group(0)}" if ymm else ""))
    if m := _STATE_ZIP.search(text):
        return EndorsementRequest(endorsement_type="ADDRESS_CHANGE", effective_date=eff,
                                  address=AddressChange(line1=m.group(1).strip(), city=m.group(2).strip(), state=m.group(3),
                                                        zip_code=m.group(4)),
                                  description=f"new address in {m.group(2).strip()}, {m.group(3)}")
    return EndorsementRequest(endorsement_type="OTHER", effective_date=eff, description="unrecognised change request")


# ----------------------------------------------------------------------------- endorsement eligibility
@dataclass
class PolicyFacts:
    line_of_business: LineOfBusiness
    state: str
    effective_date: date
    expiration_date: date
    insured_risks: dict[str, Any]
    coverages: list[dict[str, Any]]
    admitted_states: tuple[str, ...]
    open_claims: int = 0
    claims_12m: int = 0
    last_claim_date: date | None = None
    past_due_amount: float = 0.0


@dataclass
class EndorsementCheck:
    status: Literal["PROCESSED", "REFERRED", "REJECTED", "NEEDS_INFO"]
    refer_to: Literal["SERVICE_SPECIALIST", "UNDERWRITER", "SALES", None] = None
    reasons: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    effective_date: date | None = None


def _deductible_of(coverages: list[dict[str, Any]], code: str) -> float | None:
    return next((c.get("deductible") for c in coverages if c.get("code") == code), None)


def check_endorsement(req: EndorsementRequest, p: PolicyFacts, today: date) -> EndorsementCheck:
    """Apply SV-END §2-§3 to a structured request. REFERRED keeps the change for a human; REJECTED explains why not."""
    eff = req.effective_date or today
    out = EndorsementCheck(status="PROCESSED", effective_date=eff, citations=["SV-END §2.2"])
    # §2.2 effective-date window
    if eff > today + timedelta(days=FUTURE_DATE_MAX_DAYS):
        return EndorsementCheck("REJECTED", reasons=[f"effective date {eff} is more than {FUTURE_DATE_MAX_DAYS} days out"],
                                citations=["SV-END §2.2"], effective_date=eff)
    if eff < today - timedelta(days=BACKDATE_MAX_DAYS):
        return EndorsementCheck("REFERRED", "SERVICE_SPECIALIST", [f"back-dated more than {BACKDATE_MAX_DAYS} days"],
                                ["SV-END §2.2"], effective_date=eff)
    if eff < today and p.last_claim_date and p.last_claim_date >= eff:
        return EndorsementCheck("REFERRED", "SERVICE_SPECIALIST", ["back-dated past a reported claim"], ["SV-END §2.2"],
                                effective_date=eff)
    if eff < p.effective_date or eff >= p.expiration_date:
        return EndorsementCheck("REJECTED", reasons=[f"effective date {eff} is outside the policy term"],
                                citations=["SV-END §2.2"], effective_date=eff)
    auto = p.line_of_business in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO)
    t = req.endorsement_type
    if t == "ADDRESS_CHANGE":
        a = req.address
        if a is None:
            return EndorsementCheck("NEEDS_INFO", missing=["full new address (street, city, state, ZIP)"], effective_date=eff)
        out.citations.append("SV-END §3.1")
        if a.state != p.state:
            ok = a.state in p.admitted_states
            return EndorsementCheck("REFERRED", "SALES",
                                    [f"move from {p.state} to {a.state} requires a new {a.state} policy" if ok
                                     else f"{a.state} is not an admitted state; policy non-renews at term end"],
                                    ["SV-END §3.1"], effective_date=eff)
        if p.line_of_business is L.HOMEOWNERS:  # the insured dwelling itself cannot move
            return EndorsementCheck("REFERRED", "UNDERWRITER", ["a new dwelling must be underwritten (new location)"],
                                    ["SV-END §3.1", "SV-END §4.1"], effective_date=eff)
    elif t == "MORTGAGEE_CHANGE":
        i = req.interest
        if i is None or (i.action != "REMOVE" and not i.name):
            return EndorsementCheck("NEEDS_INFO", missing=["name of the new mortgagee/lienholder"], effective_date=eff)
        if i.interest_type == "LIENHOLDER" and auto and len(p.insured_risks.get("vehicles", [])) > 1 and not i.vin:
            return EndorsementCheck("NEEDS_INFO", missing=["VIN of the financed vehicle"], effective_date=eff)
        out.citations.append("SV-END §3.2")
    elif t == "VEHICLE_CHANGE":
        v = req.vehicle
        if not auto:
            return EndorsementCheck("REJECTED", reasons=["vehicles can only be changed on an auto policy"], effective_date=eff)
        missing = [k for k, val in (("VIN", v and v.vin), ("year/make/model", v and v.year and v.make), ("vehicle value", v and v.value)) if not val]
        if v is not None and v.action == "REPLACE" and not v.replaces_vin and len(p.insured_risks.get("vehicles", [])) > 1:
            missing.append("VIN of the vehicle being replaced")
        if missing:
            return EndorsementCheck("NEEDS_INFO", missing=missing, citations=["SV-END §3.3"], effective_date=eff)
        out.citations.append("SV-END §3.3")
        count = len(p.insured_risks.get("vehicles", [])) + (1 if v.action == "ADD" else 0)
        reasons = []
        if v.value > VEHICLE_MAX_VALUE:
            reasons.append(f"vehicle value ${v.value:,.0f} exceeds the ${VEHICLE_MAX_VALUE:,.0f} self-service limit")
        if v.salvage_title:
            reasons.append("vehicle does not have a clean title")
        if count > MAX_VEHICLES:
            reasons.append(f"policy would have {count} vehicles (self-service maximum {MAX_VEHICLES})")
        if reasons:
            return EndorsementCheck("REFERRED", "UNDERWRITER", reasons, out.citations, effective_date=eff)
    elif t == "DRIVER_CHANGE":
        d = req.driver
        if not auto:
            return EndorsementCheck("REJECTED", reasons=["drivers can only be changed on an auto policy"], effective_date=eff)
        out.citations.append("SV-END §3.4")
        if d is None or not d.name:
            return EndorsementCheck("NEEDS_INFO", missing=["driver's full name"], citations=out.citations, effective_date=eff)
        if d.action == "REMOVE":
            names = [x.get("name", "").lower() for x in p.insured_risks.get("drivers", [])]
            if d.name.lower() not in names:
                return EndorsementCheck("REJECTED", reasons=[f"{d.name} is not a listed driver"], citations=out.citations, effective_date=eff)
            if not d.removal_confirmed:
                return EndorsementCheck("NEEDS_INFO", missing=["confirmation the driver no longer lives in the household or has other insurance"],
                                        citations=out.citations, effective_date=eff)
            if len(names) == 1:
                return EndorsementCheck("REJECTED", reasons=["the only driver cannot be removed"], citations=out.citations, effective_date=eff)
        else:
            if d.age is None:
                return EndorsementCheck("NEEDS_INFO", missing=["driver's age / date of birth"], citations=out.citations, effective_date=eff)
            reasons = []
            if not DRIVER_MIN_AGE <= d.age <= DRIVER_MAX_AGE:
                reasons.append(f"driver age {d.age} is outside {DRIVER_MIN_AGE}-{DRIVER_MAX_AGE}")
            if d.at_fault_accidents_3y or d.major_violation:
                reasons.append("at-fault accident or major violation in the last 3 years")
            if reasons:
                return EndorsementCheck("REFERRED", "UNDERWRITER", reasons, out.citations, effective_date=eff)
    elif t == "DEDUCTIBLE_CHANGE":
        dc = req.deductible
        out.citations.append("SV-END §3.5")
        if dc is None:
            return EndorsementCheck("NEEDS_INFO", missing=["coverage and the new deductible amount"], citations=out.citations, effective_date=eff)
        current = _deductible_of(p.coverages, dc.coverage_code)
        if current is None:
            return EndorsementCheck("REJECTED", reasons=[f"coverage {dc.coverage_code} on this policy has no deductible"],
                                    citations=out.citations, effective_date=eff)
        options = PROPERTY_DEDUCTIBLE_OPTIONS if p.line_of_business in PROPERTY_LINES else AUTO_DEDUCTIBLE_OPTIONS
        if dc.new_deductible not in options:
            return EndorsementCheck("REJECTED", reasons=[f"${dc.new_deductible:,.0f} is not a filed option "
                                                         f"({', '.join(f'${o:,.0f}' for o in options)})"],
                                    citations=out.citations, effective_date=eff)
        if dc.new_deductible == current:
            return EndorsementCheck("REJECTED", reasons=[f"{dc.coverage_code} deductible is already ${current:,.0f}"],
                                    citations=out.citations, effective_date=eff)
        if dc.new_deductible < current and (p.open_claims or p.claims_12m):
            why = "an open claim" if p.open_claims else "a claim in the past 12 months"
            return EndorsementCheck("REJECTED", reasons=[f"deductible decreases are not allowed with {why}"],
                                    citations=out.citations + ["SV-END §2.3"], effective_date=eff)
    else:
        return EndorsementCheck("REFERRED", "SERVICE_SPECIALIST", ["change type is not self-service eligible"],
                                ["SV-END §4.1"], effective_date=eff)
    if p.past_due_amount > 0:  # §2.4 any change on a past-due policy goes to a specialist
        return EndorsementCheck("REFERRED", "SERVICE_SPECIALIST", [f"policy has a past-due balance of ${p.past_due_amount:,.2f}"],
                                out.citations + ["SV-END §2.4"], effective_date=eff)
    return out


def apply_endorsement(req: EndorsementRequest, risks: dict[str, Any], coverages: list[dict[str, Any]],
                      interests: list[dict[str, Any]], lob: LineOfBusiness) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], str]:
    """Return the post-change (insured_risks, coverages, additional_interests, summary). Pure: inputs are not mutated."""
    risks, coverages, interests = deepcopy(risks), deepcopy(coverages), deepcopy(interests)
    t = req.endorsement_type
    if t == "ADDRESS_CHANGE" and req.address:
        a = req.address
        if lob in (L.PERSONAL_AUTO, L.COMMERCIAL_AUTO):
            risks["garaging_zip"] = a.zip_code
        else:
            risks["property_address"] = f"{a.line1}, {a.city}, {a.state} {a.zip_code}"
        summary = f"address changed to {a.city}, {a.state} {a.zip_code}"
    elif t == "MORTGAGEE_CHANGE" and req.interest:
        i = req.interest
        keep = [x for x in interests if not (x.get("type") == i.interest_type and (i.vin is None or x.get("vin") == i.vin))]
        if i.action != "REMOVE":
            keep.append({"type": i.interest_type, "name": i.name, **({"vin": i.vin} if i.vin else {})})
        interests = keep
        if i.interest_type == "MORTGAGEE" and "mortgagee" in risks:
            risks["mortgagee"] = None if i.action == "REMOVE" else i.name
        for v in risks.get("vehicles", []):
            if i.interest_type == "LIENHOLDER" and (i.vin is None or v.get("vin") == i.vin):
                v["lienholder"] = None if i.action == "REMOVE" else i.name
        summary = f"{i.interest_type.lower()} {'removed' if i.action == 'REMOVE' else f'set to {i.name}'}"
    elif t == "VEHICLE_CHANGE" and req.vehicle:
        v = req.vehicle
        new = {"vin": v.vin, "year": v.year, "make": v.make, "model": v.model, "body_type": v.body_type, "value": v.value,
               "usage": v.usage, "annual_mileage": v.annual_mileage, "salvage_title": v.salvage_title, "anti_theft": False,
               "lienholder": v.lienholder}
        vehicles = list(risks.get("vehicles", []))
        if v.action == "REPLACE":
            idx = next((k for k, x in enumerate(vehicles) if x.get("vin") == v.replaces_vin), 0 if len(vehicles) == 1 else None)
            if idx is None:
                raise ValueError(f"vehicle {v.replaces_vin} is not on the policy")
            old = vehicles[idx]
            vehicles[idx] = new
            interests = [x for x in interests if x.get("vin") != old.get("vin")]
            summary = f"replaced {old.get('year')} {old.get('make')} {old.get('model')} with {v.year} {v.make} {v.model}"
        else:
            vehicles.append(new)
            summary = f"added {v.year} {v.make} {v.model}"
        risks["vehicles"] = vehicles
        if v.lienholder:
            interests.append({"type": "LIENHOLDER", "name": v.lienholder, "vin": v.vin})
    elif t == "DRIVER_CHANGE" and req.driver:
        d = req.driver
        drivers = list(risks.get("drivers", []))
        if d.action == "REMOVE":
            drivers = [x for x in drivers if x.get("name", "").lower() != (d.name or "").lower()]
            summary = f"removed driver {d.name}"
        else:
            drivers.append({"name": d.name, "age": d.age, "years_licensed": d.years_licensed if d.years_licensed is not None
                            else max(0, (d.age or 16) - 16), "relationship": d.relationship,
                            "at_fault_accidents_3y": d.at_fault_accidents_3y, "violations_3y": d.violations_3y,
                            "dui_5y": d.major_violation, "license_suspended": False})
            summary = f"added driver {d.name} (age {d.age})"
        risks["drivers"] = drivers
    elif t == "DEDUCTIBLE_CHANGE" and req.deductible:
        dc = req.deductible
        old, label = None, dc.coverage_code
        for c in coverages:
            if c.get("code") == dc.coverage_code:
                old, c["deductible"] = c.get("deductible"), dc.new_deductible
                label = c.get("name") or label
        summary = f"{label} deductible ${old or 0:,.0f} -> ${dc.new_deductible:,.0f}"
    else:
        raise ValueError(f"cannot apply {t}")
    return risks, coverages, interests, summary


def prorate(annual_delta: float, effective: date, term_start: date, term_end: date) -> float:
    """Pro-rata premium for the rest of the term (SV-END §2.4 measures the remaining-term amount)."""
    total = max((term_end - term_start).days, 1)
    remaining = max((term_end - max(effective, term_start)).days, 0)
    return round(annual_delta * remaining / total, 2)


# ----------------------------------------------------------------------------- billing relief (SV-BIL §3-§4)
@dataclass
class BillingFacts:
    state: str
    status: str
    past_due_amount: float
    balance_due: float
    next_due_date: date | None
    grace_period_end: date | None
    grace_extensions_used_12m: int
    fee_waivers_used_12m: int
    nsf_count_12m: int
    nsf_within_6m: bool
    tenure_years: float
    current_last_6m: bool
    unwaived_fee: float | None = None  # most recent late/NSF fee not yet waived
    unwaived_fee_id: str | None = None
    autopay_enabled: bool = False


@dataclass
class BillingOption:
    action: Literal["GRACE_EXTENSION", "PAYMENT_LINK", "FEE_WAIVER", "PAYMENT_PLAN_CHANGE", "NONE"]
    approved: bool
    citation: str
    details: str
    amount: float | None = None
    new_due_date: date | None = None
    requires_specialist: bool = False


def grace_extension(b: BillingFacts, today: date, days: int = rules.GRACE_EXTENSION_MAX_DAYS) -> BillingOption:
    days = min(days, rules.GRACE_EXTENSION_MAX_DAYS)
    if b.past_due_amount <= 0:
        return BillingOption("GRACE_EXTENSION", False, "SV-BIL §3.3", "no past-due balance - nothing to extend")
    base = b.grace_period_end or (b.next_due_date or today) + timedelta(days=rules.grace_period_days(b.state))
    new_end = max(base, today) + timedelta(days=days)
    if b.grace_extensions_used_12m >= 1:
        return BillingOption("GRACE_EXTENSION", False, "SV-BIL §3.3", "a grace extension was already used in the last 12 "
                             "months; additional extensions require a billing specialist", b.past_due_amount, new_end, True)
    if b.nsf_within_6m:
        return BillingOption("GRACE_EXTENSION", False, "SV-BIL §3.3", "a returned (NSF) payment in the last 6 months "
                             "makes the account ineligible for a self-service extension", b.past_due_amount, new_end, True)
    return BillingOption("GRACE_EXTENSION", True, "SV-BIL §3.3",
                         f"one-time {days}-day grace extension (first in 12 months, no NSF in 6 months)", b.past_due_amount, new_end)


def fee_waiver(b: BillingFacts) -> BillingOption:
    if not b.unwaived_fee:
        return BillingOption("FEE_WAIVER", False, "SV-BIL §4.3", "no late or NSF fee on the account to waive")
    reasons = []
    if b.fee_waivers_used_12m >= 1:
        reasons.append("a fee waiver was already used in the last 12 months")
    if b.tenure_years < rules.FEE_WAIVER_MIN_TENURE_YEARS:
        reasons.append(f"tenure {b.tenure_years:.1f} years is under {rules.FEE_WAIVER_MIN_TENURE_YEARS}")
    if not b.current_last_6m:
        reasons.append("account was not current for the prior 6 months")
    if reasons:
        return BillingOption("FEE_WAIVER", False, "SV-BIL §4.3", "; ".join(reasons) + " - a billing specialist may grant a "
                             "discretionary credit (GOV-AUTH §2.3)", b.unwaived_fee, requires_specialist=True)
    return BillingOption("FEE_WAIVER", True, "SV-BIL §4.3", f"waive the ${b.unwaived_fee:,.2f} fee (tenure "
                         f"{b.tenure_years:.1f} years, current for 6 months, first waiver in 12 months)", b.unwaived_fee)


def payment_link(b: BillingFacts) -> BillingOption:
    amount = b.past_due_amount or b.balance_due
    if amount <= 0:
        return BillingOption("PAYMENT_LINK", False, "SV-BIL §3.4", "no balance due")
    return BillingOption("PAYMENT_LINK", True, "SV-BIL §3.4",
                         f"secure one-time payment link for ${amount:,.2f}, valid {PAYMENT_LINK_TTL_HOURS} hours", amount)
