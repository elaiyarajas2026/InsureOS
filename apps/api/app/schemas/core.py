"""REST API contracts for the Core Insurance Mock Engine entities.

Convention per entity:
  <X>Create  - client-writable fields (strict: unknown fields rejected)
  <X>Update  - all-optional partial of <X>Create (see `partial`)
  <X>Read    - full representation (server-generated ids, numbers, timestamps, derived fields)
"""
from __future__ import annotations

import copy
from datetime import date, datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, create_model, model_validator

from app.schemas.enums import (
    AgentRunStatus,
    AppetiteFit,
    BillingStatus,
    Channel,
    ClaimStatus,
    ComplexityTier,
    CoverageValidationStatus,
    CreditTier,
    CustomerIntent,
    CustomerType,
    Direction,
    EventStatus,
    EventType,
    FraudAlertStatus,
    FraudRiskClass,
    HITLStatus,
    InstallmentStatus,
    InteractionType,
    KBCategory,
    LeadSource,
    LeadStatus,
    LeadTier,
    LineOfBusiness,
    LossCause,
    MaritalStatus,
    NotificationStatus,
    PackageTier,
    PaymentMethod,
    PaymentPlan,
    PolicyStatus,
    Priority,
    ProviderType,
    QuoteStatus,
    RenewalOutcomeType,
    RiskTier,
    ServiceCaseStatus,
    SeverityLevel,
    SIUCaseStatus,
    SIUDisposition,
    StaffRole,
    SubmissionChannel,
    SubmissionStatus,
    TransactionType,
    UWDecisionType,
    WatchlistEntityType,
    WatchlistSource,
)
from app.schemas.risk import validate_risk_details

Json = dict[str, Any]
JsonList = list[dict[str, Any]]
State = str  # 2-letter USPS code; constrained via Field below


class WriteModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime
    updated_at: datetime


def partial(model: type[BaseModel], name: str) -> type[BaseModel]:
    """Build an all-optional PATCH model from a Create model (validators are not inherited)."""
    fields: dict[str, Any] = {}
    for n, f in model.model_fields.items():
        fi = copy.copy(f)  # keep constraints (patterns, ranges) but make optional
        fi.default = None
        fi.default_factory = None
        fields[n] = (Optional[f.annotation], fi)
    return create_model(name, __config__=ConfigDict(extra="forbid"), **fields)  # type: ignore[call-overload]


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


STATE = Field(min_length=2, max_length=2, pattern=r"^[A-Z]{2}$")
ZIP = Field(pattern=r"^\d{5}(-\d{4})?$")
PHONE = Field(pattern=r"^\+?1?\d{10}$")


# ============================================================== parties
class CustomerCreate(WriteModel):
    customer_type: CustomerType = CustomerType.INDIVIDUAL
    first_name: str | None = None
    last_name: str | None = None
    business_name: str | None = None
    email: EmailStr
    phone: str = PHONE
    date_of_birth: date | None = None
    address_line1: str
    city: str
    state: str = STATE
    zip_code: str = ZIP
    marital_status: MaritalStatus | None = None
    household_size: int = Field(1, ge=1, le=20)
    dependents: int = Field(0, ge=0, le=15)
    occupation: str | None = None
    annual_income: float | None = Field(None, ge=0)
    homeowner: bool = False
    credit_tier: CreditTier = CreditTier.GOOD
    customer_since: date | None = None
    preferred_channel: Channel = Channel.EMAIL
    life_events: JsonList = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _name_required(self):
        if self.customer_type is CustomerType.BUSINESS and not self.business_name:
            raise ValueError("business_name is required for BUSINESS customers")
        if self.customer_type is CustomerType.INDIVIDUAL and not (self.first_name and self.last_name):
            raise ValueError("first_name and last_name are required for INDIVIDUAL customers")
        return self


CustomerUpdate = partial(CustomerCreate, "CustomerUpdate")


class CustomerRead(ReadModel):
    customer_number: str
    customer_type: CustomerType
    first_name: str | None
    last_name: str | None
    business_name: str | None
    display_name: str
    email: str
    phone: str
    date_of_birth: date | None
    address_line1: str
    city: str
    state: str
    zip_code: str
    marital_status: MaritalStatus | None
    household_size: int
    dependents: int
    occupation: str | None
    annual_income: float | None
    homeowner: bool
    credit_tier: CreditTier
    customer_since: date
    lifetime_value: float
    engagement_score: float
    preferred_channel: Channel
    life_events: JsonList
    tags: list[str]


class StaffCreate(WriteModel):
    role: StaffRole
    full_name: str
    email: EmailStr
    territory: str | None = None
    licensed_states: list[str] = Field(default_factory=list)
    specialties: list[str] = Field(default_factory=list)
    max_complexity: ComplexityTier | None = None
    authority_limit: float = Field(0, ge=0)
    capacity: int = Field(25, ge=1)
    current_workload: int = Field(0, ge=0)
    performance_score: float = Field(0.5, ge=0, le=1)
    active: bool = True


StaffUpdate = partial(StaffCreate, "StaffUpdate")


class StaffRead(ReadModel):
    employee_number: str
    role: StaffRole
    full_name: str
    email: str
    territory: str | None
    licensed_states: list[str]
    specialties: list[str]
    max_complexity: str | None
    authority_limit: float
    capacity: int
    current_workload: int
    performance_score: float
    active: bool


class ServiceProviderCreate(WriteModel):
    provider_type: ProviderType
    name: str
    tax_id: str
    phone: str = PHONE
    address_line1: str
    city: str
    state: str = STATE
    zip_code: str = ZIP
    preferred_network: bool = False
    notes: str | None = None


ServiceProviderUpdate = partial(ServiceProviderCreate, "ServiceProviderUpdate")


class ServiceProviderRead(ReadModel):
    provider_type: ProviderType
    name: str
    tax_id: str
    phone: str
    address_line1: str
    city: str
    state: str
    zip_code: str
    preferred_network: bool
    notes: str | None


# ============================================================== catalog & market
class ProductRead(ReadModel):
    product_code: str
    line_of_business: LineOfBusiness
    name: str
    description: str
    is_commercial: bool
    coverages: JsonList
    eligible_states: list[str]
    min_premium: float
    bundle_partners: list[str]
    target_segments: list[str]
    kb_reference: str | None
    active: bool


class CompetitorBenchmarkRead(ReadModel):
    line_of_business: LineOfBusiness
    state: str
    risk_tier: RiskTier
    carrier_name: str
    avg_annual_premium: float
    low_premium: float
    high_premium: float
    market_share_pct: float
    as_of_date: date


# ============================================================== acquisition
class LeadCreate(WriteModel):
    customer_id: str | None = None
    first_name: str
    last_name: str
    business_name: str | None = None
    email: str | None = None  # validity is judged by Agent 10 (UW-GEN §3.1), not rejected at intake
    phone: str | None = None
    date_of_birth: date | None = None
    state: str = STATE
    zip_code: str = ZIP
    product_interest: LineOfBusiness
    source: LeadSource
    campaign_code: str | None = None
    digital_signals: Json = Field(default_factory=dict)
    current_carrier: str | None = None
    current_premium: float | None = Field(None, ge=0)
    notes: str | None = None
    status: LeadStatus = LeadStatus.NEW
    qualification_score: float | None = Field(None, ge=0, le=100)
    conversion_probability: float | None = Field(None, ge=0, le=1)
    lead_tier: LeadTier | None = None
    assigned_rep_id: str | None = None
    captured_at: datetime | None = None


LeadUpdate = partial(LeadCreate, "LeadUpdate")


class LeadRead(ReadModel):
    lead_number: str
    customer_id: str | None
    first_name: str
    last_name: str
    business_name: str | None
    email: str | None
    phone: str | None
    date_of_birth: date | None
    state: str
    zip_code: str
    product_interest: LineOfBusiness
    source: LeadSource
    campaign_code: str | None
    digital_signals: Json
    current_carrier: str | None
    current_premium: float | None
    notes: str | None
    status: LeadStatus
    qualification_score: float | None
    conversion_probability: float | None
    lead_tier: LeadTier | None
    assigned_rep_id: str | None
    captured_at: datetime


class SubmissionCreate(WriteModel):
    lead_id: str | None = None
    customer_id: str
    line_of_business: LineOfBusiness
    channel: SubmissionChannel = SubmissionChannel.DIRECT
    broker_name: str | None = None
    broker_email: str | None = None
    state: str = STATE
    risk_details: Json
    requested_coverages: JsonList = Field(default_factory=list)
    loss_history: JsonList = Field(default_factory=list)
    external_risk_data: Json = Field(default_factory=dict)
    requested_effective_date: date
    status: SubmissionStatus = SubmissionStatus.RECEIVED
    priority: Priority = Priority.NORMAL
    assigned_underwriter_id: str | None = None

    @model_validator(mode="after")
    def _validate_risk(self):
        self.risk_details = validate_risk_details(self.line_of_business, self.risk_details).model_dump(mode="json")
        return self


SubmissionUpdate = partial(SubmissionCreate, "SubmissionUpdate")


class SubmissionRead(ReadModel):
    submission_number: str
    lead_id: str | None
    customer_id: str
    line_of_business: LineOfBusiness
    channel: SubmissionChannel
    broker_name: str | None
    broker_email: str | None
    state: str
    risk_details: Json
    requested_coverages: JsonList
    loss_history: JsonList
    external_risk_data: Json
    requested_effective_date: date
    status: SubmissionStatus
    priority: Priority
    received_at: datetime
    sla_due_at: datetime
    assigned_underwriter_id: str | None


class UWDecisionCreate(WriteModel):
    submission_id: str
    decision: UWDecisionType
    appetite_fit: AppetiteFit
    risk_tier: RiskTier
    risk_score: float = Field(ge=0, le=100)
    approved_terms: Json = Field(default_factory=dict)
    conditions: list[str] = Field(default_factory=list)
    cited_guidelines: list[str] = Field(default_factory=list)
    rationale: str
    letter_draft: str | None = None
    decided_by: str
    is_final: bool = True
    reviewer_feedback: str | None = None


UWDecisionUpdate = partial(UWDecisionCreate, "UWDecisionUpdate")


class UWDecisionRead(ReadModel):
    submission_id: str
    decision: UWDecisionType
    appetite_fit: AppetiteFit
    risk_tier: RiskTier
    risk_score: float
    approved_terms: Json
    conditions: list[str]
    cited_guidelines: list[str]
    rationale: str
    letter_draft: str | None
    decided_by: str
    decided_at: datetime
    is_final: bool
    reviewer_feedback: str | None


class QuoteCreate(WriteModel):
    submission_id: str | None = None
    uw_decision_id: str | None = None
    customer_id: str
    line_of_business: LineOfBusiness
    state: str = STATE
    package_tier: PackageTier
    risk_tier: RiskTier = RiskTier.STANDARD
    coverages: JsonList
    premium_breakdown: Json = Field(default_factory=dict)
    total_premium: float = Field(gt=0)
    payment_plan: PaymentPlan = PaymentPlan.MONTHLY
    effective_date: date
    expiration_date: date
    valid_until: date
    status: QuoteStatus = QuoteStatus.DRAFT
    producer_id: str | None = None
    conversion_likelihood: float | None = Field(None, ge=0, le=1)
    term_months: int = Field(12, ge=6, le=360)
    endorsements: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _dates(self):
        if self.expiration_date <= self.effective_date:
            raise ValueError("expiration_date must be after effective_date")
        return self


QuoteUpdate = partial(QuoteCreate, "QuoteUpdate")


class QuoteRead(ReadModel):
    quote_number: str
    submission_id: str | None
    uw_decision_id: str | None
    customer_id: str
    line_of_business: LineOfBusiness
    state: str
    package_tier: PackageTier
    risk_tier: RiskTier
    coverages: JsonList
    premium_breakdown: Json
    total_premium: float
    payment_plan: PaymentPlan
    effective_date: date
    expiration_date: date
    valid_until: date
    status: QuoteStatus
    producer_id: str | None
    bound_at: datetime | None
    conversion_likelihood: float | None
    term_months: int
    endorsements: list[str]


# ============================================================== policy & billing
class PolicyCreate(WriteModel):
    customer_id: str
    quote_id: str | None = None
    line_of_business: LineOfBusiness
    state: str = STATE
    status: PolicyStatus = PolicyStatus.PENDING_ISSUANCE
    risk_tier: RiskTier = RiskTier.STANDARD
    effective_date: date
    expiration_date: date
    original_inception_date: date | None = None
    term_months: int = 12
    coverages: JsonList
    insured_risks: Json
    endorsements: JsonList = Field(default_factory=list)
    discounts: JsonList = Field(default_factory=list)
    additional_interests: JsonList = Field(default_factory=list)
    total_premium: float = Field(gt=0)
    prior_term_premium: float | None = None
    renewal_premium: float | None = None
    payment_plan: PaymentPlan = PaymentPlan.MONTHLY
    renewal_count: int = 0
    telematics_enrolled: bool = False
    producer_id: str | None = None

    @model_validator(mode="after")
    def _validate(self):
        if self.expiration_date <= self.effective_date:
            raise ValueError("expiration_date must be after effective_date")
        self.insured_risks = validate_risk_details(self.line_of_business, self.insured_risks).model_dump(mode="json")
        return self


PolicyUpdate = partial(PolicyCreate, "PolicyUpdate")


class PolicyRead(ReadModel):
    policy_number: str
    customer_id: str
    quote_id: str | None
    line_of_business: LineOfBusiness
    product_code: str
    state: str
    status: PolicyStatus
    risk_tier: RiskTier
    effective_date: date
    expiration_date: date
    original_inception_date: date
    term_months: int
    coverages: JsonList
    insured_risks: Json
    endorsements: JsonList
    discounts: JsonList
    additional_interests: JsonList
    total_premium: float
    prior_term_premium: float | None
    renewal_premium: float | None
    payment_plan: PaymentPlan
    renewal_count: int
    telematics_enrolled: bool
    documents: JsonList
    producer_id: str | None
    issued_at: datetime | None
    cancelled_at: datetime | None
    cancellation_reason: str | None


class BillingAccountUpdate(WriteModel):
    payment_method: PaymentMethod | None = None
    autopay_enabled: bool | None = None
    status: BillingStatus | None = None
    next_due_date: date | None = None
    grace_period_end: date | None = None


class BillingAccountRead(ReadModel):
    account_number: str
    customer_id: str
    policy_id: str
    payment_plan: PaymentPlan
    payment_method: PaymentMethod
    autopay_enabled: bool
    status: BillingStatus
    total_billed: float
    total_paid: float
    balance_due: float
    past_due_amount: float
    next_due_date: date | None
    grace_period_end: date | None
    nsf_count_12m: int
    fee_waivers_used_12m: int
    grace_extensions_used_12m: int


class InstallmentRead(ReadModel):
    billing_account_id: str
    installment_number: int
    due_date: date
    amount: float
    installment_fee: float
    status: InstallmentStatus
    paid_at: datetime | None


class TransactionRead(ReadModel):
    billing_account_id: str
    transaction_type: TransactionType
    amount: float
    description: str
    posted_at: datetime
    reference: str | None


class RenewalOutcomeRead(ReadModel):
    policy_id: str
    customer_id: str
    term_end_date: date
    prior_premium: float
    offered_premium: float
    rate_change_pct: float
    churn_score_at_offer: float | None
    retention_offer: Json | None
    outcome: RenewalOutcomeType
    notes: str | None


# ============================================================== claims & SIU
class ClaimCreate(WriteModel):
    policy_id: str
    loss_date: date
    report_channel: Channel
    loss_cause: LossCause
    loss_description: str = Field(min_length=10)
    loss_location: Json = Field(default_factory=dict)
    involved_parties: JsonList = Field(default_factory=list)
    injuries_reported: bool = False
    injury_details: str | None = None
    police_report_number: str | None = None
    vin: str | None = None
    attachments: JsonList = Field(default_factory=list)
    provider_ids: list[str] = Field(default_factory=list)
    attorney_represented: bool = False
    estimated_loss_amount: float = Field(0, ge=0)
    reserve_amount: float = Field(0, ge=0)
    deductible: float = Field(0, ge=0)
    status: ClaimStatus = ClaimStatus.REGISTERED
    coverage_validation_status: CoverageValidationStatus | None = None
    complexity_tier: ComplexityTier | None = None
    severity_level: SeverityLevel | None = None
    stp_eligible: bool | None = None
    fraud_score: float | None = Field(None, ge=0, le=100)
    fraud_risk_classification: FraudRiskClass | None = None
    payment_hold: bool = False
    assigned_adjuster_id: str | None = None
    catastrophe_code: str | None = None
    subrogation_potential: bool = False


ClaimUpdate = partial(ClaimCreate, "ClaimUpdate")


class ClaimRead(ReadModel):
    claim_number: str
    policy_id: str
    customer_id: str
    line_of_business: LineOfBusiness
    loss_date: date
    reported_at: datetime
    report_channel: Channel
    loss_cause: LossCause
    loss_description: str
    loss_location: Json
    involved_parties: JsonList
    injuries_reported: bool
    injury_details: str | None
    police_report_number: str | None
    vin: str | None
    attachments: JsonList
    provider_ids: list[str]
    attorney_represented: bool
    estimated_loss_amount: float
    reserve_amount: float
    paid_amount: float
    deductible: float
    coverage_validation_status: CoverageValidationStatus | None
    status: ClaimStatus
    complexity_tier: ComplexityTier | None
    severity_level: SeverityLevel | None
    stp_eligible: bool | None
    fraud_score: float | None
    fraud_risk_classification: FraudRiskClass | None
    payment_hold: bool
    assigned_adjuster_id: str | None
    catastrophe_code: str | None
    subrogation_potential: bool
    closed_at: datetime | None


class WatchlistCreate(WriteModel):
    entity_type: WatchlistEntityType
    entity_value: str
    source: WatchlistSource = WatchlistSource.INTERNAL_SIU
    reason: str
    risk_level: FraudRiskClass = FraudRiskClass.HIGH
    reference_case: str | None = None
    listed_on: date | None = None
    active: bool = True


WatchlistUpdate = partial(WatchlistCreate, "WatchlistUpdate")


class WatchlistRead(ReadModel):
    entity_type: WatchlistEntityType
    entity_value: str
    normalized_value: str
    source: WatchlistSource
    reason: str
    risk_level: FraudRiskClass
    reference_case: str | None
    listed_on: date
    active: bool


class FraudAlertRead(ReadModel):
    claim_id: str
    fraud_score: float
    classification: FraudRiskClass
    anomaly_findings: JsonList
    watchlist_matches: JsonList
    network_indicators: JsonList
    report_markdown: str | None
    status: FraudAlertStatus
    generated_by: str


class SIUCaseUpdate(WriteModel):
    investigator_id: str | None = None
    status: SIUCaseStatus | None = None
    disposition: SIUDisposition | None = None
    disposition_notes: str | None = None
    amount_saved: float | None = Field(None, ge=0)


class SIUCaseRead(ReadModel):
    case_number: str
    claim_id: str
    fraud_alert_id: str | None
    investigator_id: str | None
    status: SIUCaseStatus
    disposition: SIUDisposition | None
    disposition_notes: str | None
    amount_saved: float
    opened_at: datetime
    closed_at: datetime | None


# ============================================================== CRM & servicing
class InteractionCreate(WriteModel):
    customer_id: str | None = None
    lead_id: str | None = None
    policy_id: str | None = None
    claim_id: str | None = None
    channel: Channel
    direction: Direction
    interaction_type: InteractionType
    subject: str
    content: str
    sentiment: float | None = Field(None, ge=-1, le=1)
    intent: CustomerIntent | None = None
    handled_by: str | None = None
    occurred_at: datetime | None = None
    meta: Json = Field(default_factory=dict)

    @model_validator(mode="after")
    def _party(self):
        if not (self.customer_id or self.lead_id):
            raise ValueError("customer_id or lead_id is required")
        return self


InteractionUpdate = partial(InteractionCreate, "InteractionUpdate")


class InteractionRead(ReadModel):
    customer_id: str | None
    lead_id: str | None
    policy_id: str | None
    claim_id: str | None
    channel: Channel
    direction: Direction
    interaction_type: InteractionType
    subject: str
    content: str
    sentiment: float | None
    intent: CustomerIntent | None
    handled_by: str | None
    occurred_at: datetime
    meta: Json


class ServiceCaseCreate(WriteModel):
    customer_id: str
    policy_id: str | None = None
    channel: Channel
    intent: CustomerIntent
    status: ServiceCaseStatus = ServiceCaseStatus.OPEN
    priority: Priority = Priority.NORMAL
    summary: str
    transcript: JsonList = Field(default_factory=list)
    sentiment: float | None = Field(None, ge=-1, le=1)
    assigned_to: str | None = None
    resolution: str | None = None


ServiceCaseUpdate = partial(ServiceCaseCreate, "ServiceCaseUpdate")


class ServiceCaseRead(ReadModel):
    case_number: str
    customer_id: str
    policy_id: str | None
    channel: Channel
    intent: CustomerIntent
    status: ServiceCaseStatus
    priority: Priority
    summary: str
    transcript: JsonList
    sentiment: float | None
    assigned_to: str | None
    resolution: str | None
    opened_at: datetime
    resolved_at: datetime | None


class NotificationRead(ReadModel):
    idempotency_key: str
    customer_id: str | None
    policy_id: str | None
    claim_id: str | None
    channel: Channel
    template: str
    recipient: str
    subject: str | None
    body: str
    status: NotificationStatus
    sent_at: datetime | None


# ============================================================== governance (read-only in Phase 1)
class PlatformEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    event_type: EventType
    trace_id: str | None
    source: str
    entity_type: str | None
    entity_id: str | None
    payload: Json
    status: EventStatus
    dispatch_log: JsonList
    error: str | None
    emitted_at: datetime
    processed_at: datetime | None


class AgentRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    trace_id: str
    parent_run_id: str | None
    agent_id: str
    trigger: str
    idempotency_key: str | None
    entity_type: str | None
    entity_id: str | None
    status: AgentRunStatus
    input_payload: Json
    output_payload: Json | None
    rationale: str | None
    confidence_score: float | None
    llm_provider: str | None
    llm_model: str | None
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int | None
    error: str | None
    escalation_reason: str | None
    hitl_task_id: str | None
    llm_fallback_used: bool
    started_at: datetime
    completed_at: datetime | None


class AuditLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    sequence_no: int
    trace_id: str
    run_id: str | None
    agent_id: str
    actor: str
    action: str
    rationale: str | None
    inputs: Json
    tools_called: JsonList
    output: Json
    confidence_score: float | None
    latency_ms: int | None
    prev_hash: str
    entry_hash: str
    created_at: datetime


class HITLTaskRead(ReadModel):
    task_number: str
    trace_id: str | None
    run_id: str | None
    agent_id: str
    task_type: str
    entity_type: str
    entity_id: str
    reason: str
    proposed_action: Json
    confidence_score: float | None
    financial_impact: float | None
    assigned_role: StaffRole
    priority: Priority
    status: HITLStatus
    reviewer_id: str | None
    reviewer_feedback: str | None
    final_payload: Json | None
    sla_due_at: datetime | None
    resume_run_id: str | None
    resolved_at: datetime | None


class KBDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    doc_code: str
    title: str
    category: KBCategory
    lines_of_business: list[str]
    version: str
    effective_date: date
    source_path: str
    checksum: str
    indexed_at: datetime


class KBChunkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    document_id: str
    chunk_index: int
    section_number: str
    heading: str
    citation: str
    content: str
    token_count: int


class KBSearchHit(BaseModel):
    citation: str
    doc_code: str
    section_number: str
    heading: str
    content: str
    score: float
