"""Strictly typed input/output contracts for the 10 InsureOS agents (SPEC §4).

Every agent returns `AgentResult[<AgentOutput>]`: a schema-validated JSON payload plus a
natural-language rationale, confidence score and the tool calls made (for the audit ledger).
Implementations arrive in Phases 3-5; the contracts are fixed here so the DB, API and UI can
be built against them.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.enums import (
    AgentId,
    AppetiteFit,
    Channel,
    ComplexityTier,
    CoverageValidationStatus,
    CustomerIntent,
    FraudRiskClass,
    LeadTier,
    LifeEventType,
    LineOfBusiness,
    LossCause,
    PackageTier,
    PaymentPlan,
    Priority,
    RiskTier,
    SeverityLevel,
    UWDecisionType,
)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


Score100 = Field(ge=0, le=100)
Prob = Field(ge=0, le=1)


# ============================================================== shared envelope
class ToolCallRecord(Contract):
    tool_name: str
    arguments: dict[str, Any]
    result_summary: dict[str, Any] | str | None = None
    latency_ms: int = 0
    success: bool = True
    error: str | None = None


class AgentResult[T: BaseModel](Contract):
    agent_id: AgentId
    trace_id: str
    run_id: str
    output: T
    rationale: str
    confidence_score: float = Prob
    tools_called: list[ToolCallRecord] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    requires_human_approval: bool = False
    hitl_task_id: str | None = None
    escalation_reason: str | None = None
    emitted_events: list[str] = Field(default_factory=list)
    latency_ms: int = 0


# ============================================================== Agent 1 - Policy Setup
class PolicySetupInput(Contract):
    quote_id: str
    uw_decision_id: str | None = None
    payment_plan: PaymentPlan | None = None
    welcome_channels: list[Channel] = Field(default_factory=lambda: [Channel.EMAIL, Channel.SMS])


class GeneratedDocument(Contract):
    document_type: Literal["DECLARATIONS", "ENDORSEMENT", "ID_CARD", "POLICY_JACKET", "WELCOME_LETTER", "EVIDENCE_OF_INSURANCE"]
    document_id: str
    url: str


class TermMismatch(Contract):
    field: str
    bound_value: Any
    approved_value: Any
    guideline_citation: str | None = None


class PolicySetupOutput(Contract):
    validation_status: Literal["PASSED", "MISMATCH_ESCALATED"]
    mismatches: list[TermMismatch] = Field(default_factory=list)
    policy_id: str | None = None
    policy_number: str | None = None
    documents_generated: list[GeneratedDocument] = Field(default_factory=list)
    billing_setup_status: Literal["CREATED", "ALREADY_EXISTS", "SKIPPED", "FAILED"]
    billing_account_number: str | None = None
    welcome_notification_status: Literal["SENT", "ALREADY_SENT", "SKIPPED", "FAILED"]
    issuance_lifecycle_status: Literal["ISSUED", "ALREADY_ISSUED", "PENDING_UW_REVIEW", "FAILED"]


# ============================================================== Agent 2 - Renewal Recommendation
class RenewalInput(Contract):
    policy_id: str
    sweep_window: Literal["T-90", "T-60", "T-30", "ON_DEMAND"] = "ON_DEMAND"


class RetentionOffer(Contract):
    offer_code: Literal["MULTI_POLICY", "LOYALTY_CREDIT", "TELEMATICS", "DEDUCTIBLE_ADJUSTMENT", "PAY_PLAN_SWITCH", "DISCRETIONARY_CREDIT"]
    description: str
    premium_impact: float  # negative = savings
    discount_pct: float = Field(ge=0, le=1)
    requires_supervisor_approval: bool = False
    citation: str | None = None


class PremiumChangeImpact(Contract):
    current_premium: float
    renewal_premium: float
    change_amount: float
    change_pct: float
    price_shock_band: Literal["NONE", "MODERATE", "HIGH", "SEVERE"]
    drivers: list[str]
    summary: str


class RenewalOutput(Contract):
    policy_number: str
    days_to_expiry: int
    churn_risk_score: float = Score100
    retention_probability: float = Prob
    risk_tier: Literal["LOW", "MEDIUM", "HIGH"]
    high_risk_outreach_flag: bool
    personalized_retention_offers: list[RetentionOffer]
    premium_change_impact_summary: PremiumChangeImpact
    automated_notice_status: Literal["SCHEDULED", "SENT", "SUPPRESSED_FOR_AGENT_OUTREACH", "NOT_DUE"]
    agent_renewal_action_plan: list[str]
    outreach_task_id: str | None = None


# ============================================================== Agent 3 - Quote Recommendation
class QuoteRecommendationInput(Contract):
    submission_id: str
    uw_decision_id: str | None = None
    requested_tier: PackageTier | None = None
    payment_plan: PaymentPlan = PaymentPlan.MONTHLY


class CoverageOption(Contract):
    code: str
    name: str
    limit: str
    deductible: float | None = None
    premium: float
    recommended: bool = True
    reason: str | None = None


class QuotePackage(Contract):
    package_tier: PackageTier
    label: Literal["Basic", "Recommended", "Premier"]
    quote_id: str | None = None
    quote_number: str | None = None
    coverages: list[CoverageOption]
    annual_premium: float
    monthly_premium: float
    discounts_applied: list[str]
    best_for: str


class CoverageGap(Contract):
    exposure: str
    severity: Literal["LOW", "MEDIUM", "HIGH"]
    plain_language_explanation: str
    recommended_fix: str
    citation: str | None = None


class CompetitorComparison(Contract):
    market_avg_premium: float
    market_low: float
    market_high: float
    our_recommended_premium: float
    position: Literal["BELOW_MARKET", "AT_MARKET", "ABOVE_MARKET"]
    percentile: float = Score100
    carriers_compared: list[str]
    summary: str


class QuoteRecommendationOutput(Contract):
    recommended_coverage_options: list[CoverageOption]
    personalized_quote_packages: list[QuotePackage] = Field(min_length=3, max_length=3)
    recommended_package: PackageTier
    plain_language_coverage_gap_analysis: list[CoverageGap]
    competitive_pricing_comparison: CompetitorComparison
    premium_optimization_tips: list[str]
    agent_talking_script: str
    quote_conversion_likelihood_score: float = Prob


# ============================================================== Agent 4 - Upsell & Cross-sell
class CrossSellInput(Contract):
    customer_id: str
    trigger_event: Literal["LIFE_EVENT", "CLAIM_CLOSED", "RENEWAL_TOUCHPOINT", "SERVICE_INTERACTION", "ON_DEMAND"]
    life_events: list[LifeEventType] = Field(default_factory=list)
    context: str | None = None


class ProtectionGap(Contract):
    gap: str
    current_state: str
    risk_explanation: str
    severity: Literal["LOW", "MEDIUM", "HIGH"]


class ProductRecommendation(Contract):
    line_of_business: LineOfBusiness
    product_code: str
    rationale: str
    estimated_annual_premium: float
    bundle_savings: float = 0
    citation: str | None = None


class ProductBundle(Contract):
    bundle_name: str
    lines: list[LineOfBusiness]
    estimated_total_premium: float
    estimated_savings: float


class CrossSellOutput(Contract):
    coverage_gap_analysis: list[ProtectionGap]
    upsell_cross_sell_recommendations: list[ProductRecommendation]
    personalized_product_bundles: list[ProductBundle]
    outreach_priority_rank: int = Field(ge=1)
    outreach_priority: Priority
    tailored_sales_pitch_script: str
    conversion_propensity_score: float = Prob
    campaign_trigger_notification: dict[str, Any]


# ============================================================== Agent 5 - Customer Service
class CustomerServiceInput(Contract):
    customer_id: str | None = None
    policy_number: str | None = None
    channel: Literal["WEB_CHAT", "EMAIL", "VOICE", "SMS"]
    message: str = Field(min_length=1)
    conversation_id: str | None = None


class EndorsementResult(Contract):
    endorsement_type: Literal["ADDRESS_CHANGE", "MORTGAGEE_CHANGE", "VEHICLE_CHANGE", "DRIVER_CHANGE", "DEDUCTIBLE_CHANGE", "OTHER"]
    status: Literal["PROCESSED", "REFERRED", "REJECTED"]
    premium_change: float = 0
    effective_date: date | None = None
    rule_citation: str | None = None
    details: str


class PaymentResolution(Contract):
    action: Literal["GRACE_EXTENSION", "PAYMENT_LINK", "FEE_WAIVER", "PAYMENT_PLAN_CHANGE", "NONE"]
    approved: bool
    amount: float | None = None
    new_due_date: date | None = None
    rule_citation: str | None = None
    details: str


class EscalationPacket(Contract):
    escalate: bool
    reason: str | None = None
    sentiment: float | None = Field(None, ge=-1, le=1)
    context_summary: str | None = None
    service_case_number: str | None = None


class CustomerServiceOutput(Contract):
    intent_classification: CustomerIntent
    secondary_signals: list[Literal["LIFE_EVENT", "NEW_LOSS", "CANCELLATION_RISK"]] = Field(default_factory=list)
    customer_facing_response: str
    inquiry_resolution_status: Literal["RESOLVED", "PENDING_CUSTOMER", "ESCALATED", "REFERRED"]
    endorsement_processing_result: EndorsementResult | None = None
    payment_resolution_recommendation: PaymentResolution | None = None
    human_escalation_packet: EscalationPacket
    case_status_update: str


# ============================================================== Agent 6 - FNOL Intake
class FNOLInput(Contract):
    policy_number: str | None = None
    channel: Literal["PORTAL", "MOBILE_APP", "EMAIL", "VOICE", "WEB_CHAT"]
    raw_input: str = Field(min_length=10)
    claimant_name: str | None = None
    claimant_contact: str | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class InvolvedParty(Contract):
    name: str
    role: Literal["INSURED", "CLAIMANT", "DRIVER", "PASSENGER", "WITNESS", "THIRD_PARTY", "ATTORNEY"]
    phone: str | None = None
    injured: bool = False


class StructuredIncident(Contract):
    loss_date: date
    loss_time: str | None = None
    loss_location: str
    loss_cause: LossCause
    description: str
    involved_parties: list[InvolvedParty]
    injuries: bool
    injury_details: str | None = None
    damages: list[str]
    police_report_number: str | None = None
    estimated_loss_amount: float | None = None


class FNOLOutput(Contract):
    structured_incident_summary: StructuredIncident
    policy_coverage_validation_status: CoverageValidationStatus
    coverage_notes: list[str]
    claim_id: str
    claim_number: str
    initial_severity_estimate: SeverityLevel
    initial_reserve: float
    preliminary_risk_flags: list[str]
    acknowledgment_notification_status: Literal["SENT", "ALREADY_SENT", "FAILED"]


# ============================================================== Agent 7 - Claim Categorization
class ClaimCategorizationInput(Contract):
    claim_id: str
    fraud_score: float | None = Field(None, ge=0, le=100)
    fraud_risk_classification: FraudRiskClass | None = None


class AdjusterAssignment(Contract):
    queue: Literal["STP_FAST_TRACK", "DESK_ADJUSTER", "SENIOR_ADJUSTER", "MAJOR_CASE", "SIU", "CAT_DESK"]
    adjuster_id: str | None = None
    adjuster_name: str | None = None
    match_reasons: list[str]


class ClaimCategorizationOutput(Contract):
    claim_number: str
    claim_type_classification: str
    complexity_tier: ComplexityTier
    severity_level: SeverityLevel
    fraud_risk_indicators: list[str]
    stp_auto_adjudication_eligible: bool
    stp_ineligibility_reasons: list[str]
    recommended_adjuster_assignment: AdjusterAssignment
    priority_routing_decision: Literal["STP_AUTO_PAY", "ADJUSTER_REVIEW", "SENIOR_ADJUSTER", "SIU_HOLD"]
    subrogation_potential: bool
    categorization_confidence_score: float = Prob


# ============================================================== Agent 8 - Fraud / Risk Assessment
class FraudAssessmentInput(Contract):
    claim_id: str
    reason: Literal["CLAIM_REGISTERED", "SUPPLEMENT_RECEIVED", "PROVIDER_BILL", "ON_DEMAND"] = "CLAIM_REGISTERED"


class FraudFinding(Contract):
    indicator: str
    weight: int
    evidence: str
    citation: str | None = None


class WatchlistMatch(Contract):
    entity_type: str
    matched_value: str
    source: str
    reason: str
    risk_level: FraudRiskClass


class NetworkIndicator(Contract):
    link_type: Literal["SHARED_PHONE", "SHARED_ADDRESS", "SHARED_EMAIL", "SHARED_PROVIDER", "SHARED_ATTORNEY", "SHARED_VIN", "DUPLICATE_PHOTO"]
    shared_value: str
    related_claim_numbers: list[str]
    description: str


class FraudAssessmentOutput(Contract):
    claim_number: str
    fraud_probability_score: float = Score100
    fraud_risk_classification: FraudRiskClass
    anomaly_detection_findings: list[FraudFinding]
    watchlist_database_matches: list[WatchlistMatch]
    suspicious_network_indicators: list[NetworkIndicator]
    siu_escalation_recommended: bool
    payment_hold_applied: bool
    siu_case_number: str | None = None
    fraud_alert_report_markdown: str


# ============================================================== Agent 9 - Underwriting Assist
class UnderwritingInput(Contract):
    submission_id: str
    external_hazard_overrides: dict[str, Any] = Field(default_factory=dict)


class GuidelineCitation(Contract):
    citation: str
    rule_summary: str
    outcome: Literal["SATISFIED", "CONDITION", "REFER", "DECLINE"]


class SLAStatus(Contract):
    received_at: datetime
    sla_due_at: datetime
    hours_remaining: float
    status: Literal["ON_TRACK", "AT_RISK", "BREACHED"]


class UnderwritingOutput(Contract):
    submission_number: str
    underwriting_recommendation: UWDecisionType
    appetite_fit: AppetiteFit
    risk_tier: RiskTier
    risk_score: float = Score100
    cited_guidelines_and_appetite_rules: list[GuidelineCitation]
    conditions: list[str]
    comprehensive_risk_summary: str
    letter_draft: str | None = None
    sla_status_and_aging_alert: SLAStatus
    submission_priority_rank: int = Field(ge=1)
    decision_audit_rationale: str
    uw_decision_id: str | None = None


# ============================================================== Agent 10 - Lead Qualification
class LeadQualificationInput(Contract):
    lead_id: str


class EligibilityCheck(Contract):
    status: Literal["ELIGIBLE", "INELIGIBLE"]
    checks: list[dict[str, Any]]
    failed_reasons: list[str]


class RepAssignment(Contract):
    staff_id: str | None
    name: str | None
    routing: Literal["ASSIGNED_TO_REP", "AUTOMATED_NURTURE", "PARTNER_REFERRAL", "DISQUALIFIED"]
    reasons: list[str]


class LeadSummaryCard(Contract):
    headline: str
    prospect_snapshot: str
    intent_signals: list[str]
    product_fit: str
    talking_points: list[str]
    risks_or_objections: list[str]


class LeadQualificationOutput(Contract):
    lead_number: str
    lead_qualification_score: float = Score100
    conversion_probability: float = Prob
    lead_tier: LeadTier
    eligibility_check_status: EligibilityCheck
    recommended_sales_rep: RepAssignment
    sales_ready_lead_summary_card: LeadSummaryCard
    next_best_action: str
    follow_up_sla_minutes: int | None = None


AGENT_CONTRACTS: dict[AgentId, tuple[type[Contract], type[Contract]]] = {
    AgentId.POLICY_SETUP: (PolicySetupInput, PolicySetupOutput),
    AgentId.RENEWAL_RECOMMENDATION: (RenewalInput, RenewalOutput),
    AgentId.QUOTE_RECOMMENDATION: (QuoteRecommendationInput, QuoteRecommendationOutput),
    AgentId.UPSELL_CROSS_SELL: (CrossSellInput, CrossSellOutput),
    AgentId.CUSTOMER_SERVICE: (CustomerServiceInput, CustomerServiceOutput),
    AgentId.FNOL_INTAKE: (FNOLInput, FNOLOutput),
    AgentId.CLAIM_CATEGORIZATION: (ClaimCategorizationInput, ClaimCategorizationOutput),
    AgentId.FRAUD_RISK: (FraudAssessmentInput, FraudAssessmentOutput),
    AgentId.UNDERWRITING_ASSIST: (UnderwritingInput, UnderwritingOutput),
    AgentId.LEAD_QUALIFICATION: (LeadQualificationInput, LeadQualificationOutput),
}
