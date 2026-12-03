"""Product catalog, market benchmarks, leads, submissions, underwriting decisions and quotes."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType, Money
from app.models.base import IdMixin, TimestampMixin, enum_col
from app.schemas.enums import (
    AppetiteFit,
    LeadSource,
    LeadStatus,
    LeadTier,
    LineOfBusiness,
    PackageTier,
    PaymentPlan,
    Priority,
    QuoteStatus,
    RiskTier,
    SubmissionChannel,
    SubmissionStatus,
    UWDecisionType,
)


class Product(IdMixin, TimestampMixin, Base):
    __tablename__ = "products"

    product_code: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    is_commercial: Mapped[bool] = mapped_column(Boolean, default=False)
    coverages: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    eligible_states: Mapped[list[str]] = mapped_column(JSONType, default=list)
    min_premium: Mapped[float] = mapped_column(Money)
    bundle_partners: Mapped[list[str]] = mapped_column(JSONType, default=list)
    target_segments: Mapped[list[str]] = mapped_column(JSONType, default=list)
    kb_reference: Mapped[str | None] = mapped_column(String(40))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class CompetitorBenchmark(IdMixin, TimestampMixin, Base):
    __tablename__ = "competitor_benchmarks"

    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), index=True)
    state: Mapped[str] = mapped_column(String(2), index=True)
    risk_tier: Mapped[RiskTier] = mapped_column(enum_col(RiskTier))
    carrier_name: Mapped[str] = mapped_column(String(80))
    avg_annual_premium: Mapped[float] = mapped_column(Money)
    low_premium: Mapped[float] = mapped_column(Money)
    high_premium: Mapped[float] = mapped_column(Money)
    market_share_pct: Mapped[float] = mapped_column(Float)
    as_of_date: Mapped[date] = mapped_column(Date())


class Lead(IdMixin, TimestampMixin, Base):
    __tablename__ = "leads"

    lead_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    first_name: Mapped[str] = mapped_column(String(80))
    last_name: Mapped[str] = mapped_column(String(80))
    business_name: Mapped[str | None] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(160))
    phone: Mapped[str | None] = mapped_column(String(20))
    date_of_birth: Mapped[date | None] = mapped_column(Date())
    state: Mapped[str] = mapped_column(String(2), index=True)
    zip_code: Mapped[str] = mapped_column(String(10))
    product_interest: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), index=True)
    source: Mapped[LeadSource] = mapped_column(enum_col(LeadSource))
    campaign_code: Mapped[str | None] = mapped_column(String(40))
    digital_signals: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    current_carrier: Mapped[str | None] = mapped_column(String(80))
    current_premium: Mapped[float | None] = mapped_column(Money)
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[LeadStatus] = mapped_column(enum_col(LeadStatus), default=LeadStatus.NEW, index=True)
    qualification_score: Mapped[float | None] = mapped_column(Float)
    conversion_probability: Mapped[float | None] = mapped_column(Float)
    lead_tier: Mapped[LeadTier | None] = mapped_column(enum_col(LeadTier))
    assigned_rep_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime())


class Submission(IdMixin, TimestampMixin, Base):
    __tablename__ = "submissions"

    submission_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("leads.id"), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), index=True)
    channel: Mapped[SubmissionChannel] = mapped_column(enum_col(SubmissionChannel))
    broker_name: Mapped[str | None] = mapped_column(String(120))
    broker_email: Mapped[str | None] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(2))
    risk_details: Mapped[dict[str, Any]] = mapped_column(JSONType)  # validated per-LOB (schemas.risk)
    requested_coverages: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    loss_history: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)  # loss runs
    external_risk_data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)  # hazard/credit feeds
    requested_effective_date: Mapped[date] = mapped_column(Date())
    status: Mapped[SubmissionStatus] = mapped_column(enum_col(SubmissionStatus), default=SubmissionStatus.RECEIVED, index=True)
    priority: Mapped[Priority] = mapped_column(enum_col(Priority), default=Priority.NORMAL)
    received_at: Mapped[datetime] = mapped_column(DateTime())
    sla_due_at: Mapped[datetime] = mapped_column(DateTime())
    assigned_underwriter_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"), index=True)


class UnderwritingDecision(IdMixin, TimestampMixin, Base):
    __tablename__ = "underwriting_decisions"

    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.id"), index=True)
    decision: Mapped[UWDecisionType] = mapped_column(enum_col(UWDecisionType))
    appetite_fit: Mapped[AppetiteFit] = mapped_column(enum_col(AppetiteFit))
    risk_tier: Mapped[RiskTier] = mapped_column(enum_col(RiskTier))
    risk_score: Mapped[float] = mapped_column(Float)  # 0-100, higher = riskier
    # Approved terms the bound quote must stay within (checked by Agent 1).
    approved_terms: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    conditions: Mapped[list[str]] = mapped_column(JSONType, default=list)
    cited_guidelines: Mapped[list[str]] = mapped_column(JSONType, default=list)
    rationale: Mapped[str] = mapped_column(Text)
    letter_draft: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str] = mapped_column(String(80))  # staff id or agent id
    decided_at: Mapped[datetime] = mapped_column(DateTime())
    is_final: Mapped[bool] = mapped_column(Boolean, default=True)
    reviewer_feedback: Mapped[str | None] = mapped_column(Text)


class Quote(IdMixin, TimestampMixin, Base):
    __tablename__ = "quotes"

    quote_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    submission_id: Mapped[str | None] = mapped_column(ForeignKey("submissions.id"), index=True)
    uw_decision_id: Mapped[str | None] = mapped_column(ForeignKey("underwriting_decisions.id"), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), index=True)
    state: Mapped[str] = mapped_column(String(2))
    package_tier: Mapped[PackageTier] = mapped_column(enum_col(PackageTier))
    risk_tier: Mapped[RiskTier] = mapped_column(enum_col(RiskTier))
    coverages: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    premium_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    total_premium: Mapped[float] = mapped_column(Money)
    payment_plan: Mapped[PaymentPlan] = mapped_column(enum_col(PaymentPlan), default=PaymentPlan.MONTHLY)
    effective_date: Mapped[date] = mapped_column(Date())
    expiration_date: Mapped[date] = mapped_column(Date())
    valid_until: Mapped[date] = mapped_column(Date())
    status: Mapped[QuoteStatus] = mapped_column(enum_col(QuoteStatus), default=QuoteStatus.DRAFT, index=True)
    producer_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"))
    bound_at: Mapped[datetime | None] = mapped_column(DateTime())
    conversion_likelihood: Mapped[float | None] = mapped_column(Float)
    term_months: Mapped[int] = mapped_column(Integer, default=12)
    endorsements: Mapped[list[str]] = mapped_column(JSONType, default=list)  # endorsement codes required by UW
