"""Business rule constants. Each constant is documented (and cited) in /data/knowledge_base.

Keeping numeric thresholds here guarantees the deterministic engines, seed data and the
RAG knowledge base agree with each other. The citation is noted next to every rule.
"""
from __future__ import annotations

from app.schemas.enums import FraudRiskClass, LineOfBusiness, PaymentPlan, SeverityLevel

# --- UW-GEN §2 Licensed jurisdictions -------------------------------------------------
LICENSED_STATES: tuple[str, ...] = ("AZ", "CA", "CO", "FL", "GA", "IL", "NC", "NY", "OH", "PA", "TX", "WA")
# UW-GEN §2.2: lines with restricted state availability
LOB_STATE_RESTRICTIONS: dict[LineOfBusiness, tuple[str, ...]] = {
    LineOfBusiness.HOMEOWNERS: tuple(s for s in LICENSED_STATES if s != "CA"),  # CA HO moratorium (wildfire)
    LineOfBusiness.COMMERCIAL_AUTO: tuple(s for s in LICENSED_STATES if s not in ("NY", "FL")),
}

# --- UW-GEN §3 Lead baseline eligibility ----------------------------------------------
LEAD_MIN_AGE = 18
LEAD_HOT_THRESHOLD = 75     # UW-GEN §3.4 qualification score >= 75 => HOT
LEAD_WARM_THRESHOLD = 50    # >= 50 => WARM; below => NURTURE

# --- UW-PA Personal auto ------------------------------------------------------------
PA_MIN_DRIVER_AGE = 16
PA_MAX_DRIVER_AGE_AUTO_APPROVE = 85      # UW-PA §2.1 older => REFER
PA_MAX_AT_FAULT_ACCIDENTS_3Y = 2         # UW-PA §3.1 more => DECLINE (standard), refer non-standard
PA_MAX_VIOLATIONS_3Y = 3                 # UW-PA §3.2 more => REFER
PA_DUI_LOOKBACK_YEARS = 5                # UW-PA §3.3 DUI => DECLINE
PA_MAX_LAPSE_DAYS_AUTO_APPROVE = 30      # UW-PA §3.4 lapse > 30 days => REFER
PA_MAX_VEHICLE_VALUE_AUTO_APPROVE = 150_000  # UW-PA §4.1
PA_MAX_VEHICLES = 6                      # UW-PA §4.3

# --- UW-HO Homeowners -----------------------------------------------------------------
HO_MAX_COV_A_AUTO_APPROVE = 1_500_000    # UW-HO §2.1
HO_ROOF_AGE_ACV_ENDORSEMENT = 15         # UW-HO §3.1 roof > 15 => ACV roof settlement endorsement
HO_ROOF_AGE_DECLINE = 25                 # UW-HO §3.1 roof > 25 (asphalt) => DECLINE
HO_DWELLING_AGE_UPDATES_REQUIRED = 50    # UW-HO §3.2
HO_WILDFIRE_REFER = 60                   # UW-HO §4.1 60-79 => CONDITIONAL_REFER
HO_WILDFIRE_DECLINE = 80                 # UW-HO §4.1 >= 80 => OUT_OF_APPETITE
HO_COASTAL_REFER_MILES = 1.0             # UW-HO §4.2
HO_MAX_VACANCY_DAYS = 60                 # UW-HO §5.2
HO_MAX_LOSSES_5Y = 2                     # UW-HO §5.1 3+ => REFER; 2+ water => DECLINE
HO_REFER_DOG_BREEDS = ("PIT BULL", "ROTTWEILER", "WOLF HYBRID", "DOBERMAN", "AKITA")  # UW-HO §5.3

# --- UW-CL Commercial ----------------------------------------------------------------
CL_OUT_OF_APPETITE_CLASSES = ("CANNABIS", "FIREWORKS", "NIGHTCLUB", "DEMOLITION", "EXPLOSIVES", "CRYPTO_MINING")
CL_REFER_CLASSES = ("RESTAURANT", "AUTO_REPAIR", "HABITATIONAL", "MANUFACTURING_LIGHT")
CL_IN_APPETITE_CLASSES = ("OFFICE", "RETAIL", "PROFESSIONAL_SERVICES", "ARTISAN_CONTRACTOR", "WHOLESALE", "MEDICAL_OFFICE")
CL_SPRINKLER_REQUIRED_TIV = 5_000_000    # UW-CL §3.1
CL_MAX_TIV_AUTO_APPROVE = 10_000_000     # UW-CL §3.2
CL_AUTO_MAX_FLEET = 50                   # UW-CL §4.1
CL_AUTO_REFER_RADIUS = 500               # UW-CL §4.2

# --- SV-BIL Billing ------------------------------------------------------------------
GRACE_PERIOD_DAYS_DEFAULT = 10           # SV-BIL §3.1
GRACE_PERIOD_DAYS_BY_STATE = {"NY": 15, "FL": 10, "CA": 10, "IL": 10, "NC": 15}
GRACE_EXTENSION_MAX_DAYS = 10            # SV-BIL §3.3 (once per rolling 12 months)
LATE_FEE = 15.00                         # SV-BIL §4.1
NSF_FEE = 25.00                          # SV-BIL §4.2
FEE_WAIVER_MIN_TENURE_YEARS = 2          # SV-BIL §4.3 (one waiver per 12 months)
INSTALLMENT_COUNT = {PaymentPlan.ANNUAL: 1, PaymentPlan.SEMI_ANNUAL: 2, PaymentPlan.QUARTERLY: 4, PaymentPlan.MONTHLY: 12}
INSTALLMENT_FEE = {PaymentPlan.ANNUAL: 0.0, PaymentPlan.SEMI_ANNUAL: 3.0, PaymentPlan.QUARTERLY: 4.0, PaymentPlan.MONTHLY: 5.0}
INSTALLMENT_FEE_AUTOPAY_MONTHLY = 2.0    # SV-BIL §2.2

# --- PC-CAT Discounts & retention authority ---------------------------------------------
DISCOUNTS = {                            # PC-CAT §3
    "MULTI_POLICY": 0.12,
    "PAID_IN_FULL": 0.05,
    "AUTOPAY": 0.03,
    "TELEMATICS": 0.08,
    "LOYALTY_3Y": 0.05,
    "CLAIMS_FREE_5Y": 0.07,
    "PROTECTIVE_DEVICES": 0.04,
}
MULTI_POLICY_ELIGIBLE = (LineOfBusiness.PERSONAL_AUTO, LineOfBusiness.HOMEOWNERS, LineOfBusiness.RENTERS, LineOfBusiness.UMBRELLA)
MAX_TOTAL_DISCOUNT = 0.30                # PC-CAT §3.9
POLICY_FEE = 25.00                       # PC-CAT §2.3
RETENTION_DISCRETIONARY_CREDIT_AUTHORITY = 0.10  # PC-CAT §5.2 / GOV-AUTH §3: >10% needs supervisor

# --- CL-STP Claims triage ------------------------------------------------------------
STP_MAX_AMOUNT = {                       # CL-STP §2.1
    "AUTO_PHYSICAL_DAMAGE": 5_000,
    "GLASS": 1_500,
    "PROPERTY": 7_500,
}
STP_MIN_CONFIDENCE = 0.90                # CL-STP §2.1 / GOV-AUTH §4
STP_MIN_POLICY_TENURE_DAYS = 60          # CL-STP §2.1
SEVERITY_BANDS: tuple[tuple[float, SeverityLevel], ...] = (  # CL-STP §3.2 (upper bound exclusive)
    (5_000, SeverityLevel.LOW),
    (25_000, SeverityLevel.MEDIUM),
    (100_000, SeverityLevel.HIGH),
    (float("inf"), SeverityLevel.SEVERE),
)

# --- CL-SIU Fraud --------------------------------------------------------------------
FRAUD_BANDS: tuple[tuple[float, FraudRiskClass], ...] = (  # CL-SIU §4 (upper bound exclusive)
    (30, FraudRiskClass.LOW),
    (60, FraudRiskClass.MEDIUM),
    (80, FraudRiskClass.HIGH),
    (101, FraudRiskClass.CRITICAL),
)
FRAUD_INDICATOR_WEIGHTS = {              # CL-SIU §2-§3
    "LOSS_SOON_AFTER_INCEPTION": 20,     # loss within 30 days of inception
    "RECENT_COVERAGE_INCREASE": 15,      # coverage increase within 60 days before loss
    "LATE_REPORTING": 10,                # reported > 30 days after loss
    "NARRATIVE_INCONSISTENCY": 15,
    "ATTORNEY_AT_FNOL": 10,
    "WATCHLIST_PERSON": 30,
    "WATCHLIST_PROVIDER": 25,
    "WATCHLIST_VIN_OR_ADDRESS": 25,
    "SHARED_CONTACT_ACROSS_CLAIMS": 15,
    "PROVIDER_RING_CONCENTRATION": 15,
    "FREQUENT_CLAIMANT": 10,             # 3+ claims in 36 months
    "DUPLICATE_PHOTO_HASH": 25,
    "FINANCIAL_DISTRESS": 10,            # past-due billing at time of loss
    "THEFT_NO_RECOVERY_HIGH_VALUE": 10,
}

# --- GOV-AUTH HITL ------------------------------------------------------------------
HITL_CONFIDENCE_THRESHOLD = 0.80         # GOV-AUTH §2.1
HITL_HIGH_IMPACT_CLAIM_PAYMENT = 25_000  # GOV-AUTH §2.3
HITL_HIGH_IMPACT_PREMIUM = 50_000        # GOV-AUTH §2.3
HITL_REVIEW_SLA_HOURS = {"URGENT": 4, "HIGH": 24, "NORMAL": 48, "LOW": 120}  # GOV-AUTH §7


def severity_for_amount(amount: float) -> SeverityLevel:
    for upper, level in SEVERITY_BANDS:
        if amount < upper:
            return level
    return SeverityLevel.SEVERE


def fraud_class_for_score(score: float) -> FraudRiskClass:
    for upper, cls in FRAUD_BANDS:
        if score < upper:
            return cls
    return FraudRiskClass.CRITICAL


def grace_period_days(state: str) -> int:
    return GRACE_PERIOD_DAYS_BY_STATE.get(state, GRACE_PERIOD_DAYS_DEFAULT)
