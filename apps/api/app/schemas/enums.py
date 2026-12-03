"""Domain enumerations shared by DB models, API contracts and agent contracts."""
from __future__ import annotations

from enum import StrEnum


# ---------------------------------------------------------------- parties
class CustomerType(StrEnum):
    INDIVIDUAL = "INDIVIDUAL"
    BUSINESS = "BUSINESS"


class CreditTier(StrEnum):
    EXCELLENT = "EXCELLENT"
    GOOD = "GOOD"
    FAIR = "FAIR"
    POOR = "POOR"


class MaritalStatus(StrEnum):
    SINGLE = "SINGLE"
    MARRIED = "MARRIED"
    DIVORCED = "DIVORCED"
    WIDOWED = "WIDOWED"


class Channel(StrEnum):
    EMAIL = "EMAIL"
    SMS = "SMS"
    PHONE = "PHONE"
    WEB_CHAT = "WEB_CHAT"
    VOICE = "VOICE"
    PORTAL = "PORTAL"
    MOBILE_APP = "MOBILE_APP"
    IN_PERSON = "IN_PERSON"
    MAIL = "MAIL"


class LifeEventType(StrEnum):
    MARRIAGE = "MARRIAGE"
    NEW_HOME = "NEW_HOME"
    NEW_VEHICLE = "NEW_VEHICLE"
    NEW_CHILD = "NEW_CHILD"
    RELOCATION = "RELOCATION"
    RETIREMENT = "RETIREMENT"
    NEW_BUSINESS = "NEW_BUSINESS"
    TEEN_DRIVER = "TEEN_DRIVER"


# ---------------------------------------------------------------- products
class LineOfBusiness(StrEnum):
    PERSONAL_AUTO = "PERSONAL_AUTO"
    HOMEOWNERS = "HOMEOWNERS"
    RENTERS = "RENTERS"
    UMBRELLA = "UMBRELLA"
    TERM_LIFE = "TERM_LIFE"
    VALUABLE_ARTICLES = "VALUABLE_ARTICLES"
    CYBER = "CYBER"
    COMMERCIAL_AUTO = "COMMERCIAL_AUTO"
    COMMERCIAL_PROPERTY = "COMMERCIAL_PROPERTY"
    BUSINESS_OWNERS = "BUSINESS_OWNERS"


class PackageTier(StrEnum):
    BASIC = "BASIC"
    RECOMMENDED = "RECOMMENDED"
    PREMIER = "PREMIER"


class PaymentPlan(StrEnum):
    ANNUAL = "ANNUAL"
    SEMI_ANNUAL = "SEMI_ANNUAL"
    QUARTERLY = "QUARTERLY"
    MONTHLY = "MONTHLY"


class RiskTier(StrEnum):
    PREFERRED = "PREFERRED"
    STANDARD = "STANDARD"
    NON_STANDARD = "NON_STANDARD"


# ---------------------------------------------------------------- acquisition
class LeadSource(StrEnum):
    WEB_QUOTE_FUNNEL = "WEB_QUOTE_FUNNEL"
    AGGREGATOR = "AGGREGATOR"
    CRM = "CRM"
    MARKETING_CAMPAIGN = "MARKETING_CAMPAIGN"
    REFERRAL = "REFERRAL"


class LeadStatus(StrEnum):
    NEW = "NEW"
    QUALIFIED = "QUALIFIED"
    ASSIGNED = "ASSIGNED"
    NURTURE = "NURTURE"
    INELIGIBLE = "INELIGIBLE"
    CONVERTED = "CONVERTED"
    LOST = "LOST"


class LeadTier(StrEnum):
    HOT = "HOT"
    WARM = "WARM"
    NURTURE = "NURTURE"
    INELIGIBLE = "INELIGIBLE"


class SubmissionChannel(StrEnum):
    BROKER = "BROKER"
    DIRECT = "DIRECT"


class SubmissionStatus(StrEnum):
    RECEIVED = "RECEIVED"
    IN_REVIEW = "IN_REVIEW"
    REFERRED = "REFERRED"
    APPROVED = "APPROVED"
    DECLINED = "DECLINED"
    QUOTED = "QUOTED"


class UWDecisionType(StrEnum):
    APPROVE = "APPROVE"
    APPROVE_WITH_CONDITIONS = "APPROVE_WITH_CONDITIONS"
    REFER = "REFER"
    DECLINE = "DECLINE"


class AppetiteFit(StrEnum):
    IN_APPETITE = "IN_APPETITE"
    CONDITIONAL_REFER = "CONDITIONAL_REFER"
    OUT_OF_APPETITE = "OUT_OF_APPETITE"


class QuoteStatus(StrEnum):
    DRAFT = "DRAFT"
    PRESENTED = "PRESENTED"
    BOUND = "BOUND"
    EXPIRED = "EXPIRED"
    DECLINED = "DECLINED"


# ---------------------------------------------------------------- policy & billing
class PolicyStatus(StrEnum):
    PENDING_ISSUANCE = "PENDING_ISSUANCE"
    ACTIVE = "ACTIVE"
    CANCELLED = "CANCELLED"
    LAPSED = "LAPSED"
    EXPIRED = "EXPIRED"
    NON_RENEWED = "NON_RENEWED"


class BillingStatus(StrEnum):
    CURRENT = "CURRENT"
    GRACE_PERIOD = "GRACE_PERIOD"
    PAST_DUE = "PAST_DUE"
    CANCELLED_NONPAY = "CANCELLED_NONPAY"
    PAID_IN_FULL = "PAID_IN_FULL"
    CLOSED = "CLOSED"


class PaymentMethod(StrEnum):
    ACH = "ACH"
    CARD = "CARD"
    CHECK = "CHECK"


class InstallmentStatus(StrEnum):
    SCHEDULED = "SCHEDULED"
    PAID = "PAID"
    PAST_DUE = "PAST_DUE"
    WAIVED = "WAIVED"
    CANCELLED = "CANCELLED"


class TransactionType(StrEnum):
    CHARGE = "CHARGE"
    PAYMENT = "PAYMENT"
    FEE = "FEE"
    NSF = "NSF"
    WAIVER = "WAIVER"
    REFUND = "REFUND"


class RenewalOutcomeType(StrEnum):
    RENEWED = "RENEWED"
    LAPSED = "LAPSED"
    SHOPPED_AND_LEFT = "SHOPPED_AND_LEFT"
    NON_RENEWED_BY_CARRIER = "NON_RENEWED_BY_CARRIER"


# ---------------------------------------------------------------- claims & fraud
class LossCause(StrEnum):
    COLLISION = "COLLISION"
    COMPREHENSIVE = "COMPREHENSIVE"
    GLASS = "GLASS"
    THEFT = "THEFT"
    VANDALISM = "VANDALISM"
    LIABILITY_BI = "LIABILITY_BI"
    LIABILITY_PD = "LIABILITY_PD"
    WATER_DAMAGE = "WATER_DAMAGE"
    FIRE = "FIRE"
    WIND_HAIL = "WIND_HAIL"
    LIGHTNING = "LIGHTNING"
    BURGLARY = "BURGLARY"
    SLIP_AND_FALL = "SLIP_AND_FALL"
    CYBER_INCIDENT = "CYBER_INCIDENT"
    MYSTERIOUS_DISAPPEARANCE = "MYSTERIOUS_DISAPPEARANCE"
    DEATH = "DEATH"


class ClaimStatus(StrEnum):
    REGISTERED = "REGISTERED"
    TRIAGED = "TRIAGED"
    IN_REVIEW = "IN_REVIEW"
    STP_APPROVED = "STP_APPROVED"
    PAYMENT_HOLD = "PAYMENT_HOLD"
    SIU_INVESTIGATION = "SIU_INVESTIGATION"
    SETTLED = "SETTLED"
    CLOSED_DENIED = "CLOSED_DENIED"
    CLOSED_NO_PAY = "CLOSED_NO_PAY"


class CoverageValidationStatus(StrEnum):
    IN_FORCE_COVERED = "IN_FORCE_COVERED"
    EXCLUSION_WARNING = "EXCLUSION_WARNING"
    LAPSED_POLICY = "LAPSED_POLICY"


class ComplexityTier(StrEnum):
    SIMPLE = "SIMPLE"
    MODERATE = "MODERATE"
    COMPLEX = "COMPLEX"
    CATASTROPHIC = "CATASTROPHIC"


class SeverityLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    SEVERE = "SEVERE"


class FraudRiskClass(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class ProviderType(StrEnum):
    BODY_SHOP = "BODY_SHOP"
    MEDICAL_CLINIC = "MEDICAL_CLINIC"
    CHIROPRACTOR = "CHIROPRACTOR"
    ATTORNEY = "ATTORNEY"
    TOWING = "TOWING"
    CONTRACTOR = "CONTRACTOR"
    WATER_MITIGATION = "WATER_MITIGATION"


class WatchlistEntityType(StrEnum):
    PERSON = "PERSON"
    PROVIDER = "PROVIDER"
    ATTORNEY = "ATTORNEY"
    VIN = "VIN"
    PROPERTY_ADDRESS = "PROPERTY_ADDRESS"
    PHONE = "PHONE"
    EMAIL = "EMAIL"
    TAX_ID = "TAX_ID"


class WatchlistSource(StrEnum):
    INTERNAL_SIU = "INTERNAL_SIU"
    NICB_MOCK = "NICB_MOCK"
    ISO_CLAIMSEARCH_MOCK = "ISO_CLAIMSEARCH_MOCK"
    STATE_DOI_MOCK = "STATE_DOI_MOCK"


class FraudAlertStatus(StrEnum):
    OPEN = "OPEN"
    UNDER_INVESTIGATION = "UNDER_INVESTIGATION"
    CLOSED = "CLOSED"


class SIUCaseStatus(StrEnum):
    OPEN = "OPEN"
    INVESTIGATING = "INVESTIGATING"
    CLOSED = "CLOSED"


class SIUDisposition(StrEnum):
    CONFIRMED_FRAUD = "CONFIRMED_FRAUD"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    INCONCLUSIVE = "INCONCLUSIVE"


# ---------------------------------------------------------------- CRM & servicing
class Direction(StrEnum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"


class InteractionType(StrEnum):
    INQUIRY = "INQUIRY"
    COMPLAINT = "COMPLAINT"
    LIFE_EVENT = "LIFE_EVENT"
    CAMPAIGN = "CAMPAIGN"
    RENEWAL_NOTICE = "RENEWAL_NOTICE"
    PAYMENT_REMINDER = "PAYMENT_REMINDER"
    WELCOME = "WELCOME"
    CLAIM_UPDATE = "CLAIM_UPDATE"
    ENDORSEMENT = "ENDORSEMENT"
    QUOTE_FOLLOW_UP = "QUOTE_FOLLOW_UP"


class CustomerIntent(StrEnum):
    POLICY_INQUIRY = "POLICY_INQUIRY"
    BILLING_ISSUE = "BILLING_ISSUE"
    ENDORSEMENT_REQUEST = "ENDORSEMENT_REQUEST"
    CLAIM_STATUS = "CLAIM_STATUS"
    COMPLAINT_ESCALATION = "COMPLAINT_ESCALATION"


class ServiceCaseStatus(StrEnum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


class Priority(StrEnum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    URGENT = "URGENT"


class NotificationStatus(StrEnum):
    QUEUED = "QUEUED"
    SENT = "SENT"
    FAILED = "FAILED"


# ---------------------------------------------------------------- staff
class StaffRole(StrEnum):
    SALES_REP = "SALES_REP"
    UNDERWRITER = "UNDERWRITER"
    ADJUSTER = "ADJUSTER"
    SIU_INVESTIGATOR = "SIU_INVESTIGATOR"
    SERVICE_SPECIALIST = "SERVICE_SPECIALIST"
    RETENTION_SPECIALIST = "RETENTION_SPECIALIST"
    SUPERVISOR = "SUPERVISOR"
    UW_OPS = "UW_OPS"


# ---------------------------------------------------------------- governance
class AgentId(StrEnum):
    POLICY_SETUP = "agent_01_policy_setup"
    RENEWAL_RECOMMENDATION = "agent_02_renewal_recommendation"
    QUOTE_RECOMMENDATION = "agent_03_quote_recommendation"
    UPSELL_CROSS_SELL = "agent_04_upsell_cross_sell"
    CUSTOMER_SERVICE = "agent_05_customer_service"
    FNOL_INTAKE = "agent_06_fnol_intake"
    CLAIM_CATEGORIZATION = "agent_07_claim_categorization"
    FRAUD_RISK = "agent_08_fraud_risk"
    UNDERWRITING_ASSIST = "agent_09_underwriting_assist"
    LEAD_QUALIFICATION = "agent_10_lead_qualification"


class AgentRunStatus(StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    REJECTED = "REJECTED"  # escalated run whose proposal a human reviewer rejected
    FAILED = "FAILED"


class HITLStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    MODIFIED = "MODIFIED"
    REJECTED = "REJECTED"


class EventType(StrEnum):
    LEAD_CAPTURED = "LEAD_CAPTURED"
    LEAD_QUALIFIED = "LEAD_QUALIFIED"
    SUBMISSION_RECEIVED = "SUBMISSION_RECEIVED"
    RISK_APPROVED = "RISK_APPROVED"
    QUOTE_GENERATED = "QUOTE_GENERATED"
    QUOTE_BOUND = "QUOTE_BOUND"
    POLICY_ISSUED = "POLICY_ISSUED"
    CUSTOMER_MESSAGE_RECEIVED = "CUSTOMER_MESSAGE_RECEIVED"
    LIFE_EVENT_DETECTED = "LIFE_EVENT_DETECTED"
    ENDORSEMENT_PROCESSED = "ENDORSEMENT_PROCESSED"
    RENEWAL_WINDOW_REACHED = "RENEWAL_WINDOW_REACHED"
    LOSS_REPORTED = "LOSS_REPORTED"
    CLAIM_REGISTERED = "CLAIM_REGISTERED"
    CLAIM_CATEGORIZED = "CLAIM_CATEGORIZED"
    FRAUD_SCORED = "FRAUD_SCORED"
    HITL_TASK_CREATED = "HITL_TASK_CREATED"
    HITL_TASK_RESOLVED = "HITL_TASK_RESOLVED"


class EventStatus(StrEnum):
    EMITTED = "EMITTED"
    DISPATCHED = "DISPATCHED"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class KBCategory(StrEnum):
    UNDERWRITING_GUIDELINES = "UNDERWRITING_GUIDELINES"
    POLICY_WORDINGS = "POLICY_WORDINGS"
    SERVICING_RULES = "SERVICING_RULES"
    CLAIMS_FRAUD_RULES = "CLAIMS_FRAUD_RULES"
    PRODUCT_CATALOG = "PRODUCT_CATALOG"
    GOVERNANCE = "GOVERNANCE"
