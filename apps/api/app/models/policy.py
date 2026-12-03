"""Policy Admin & Billing core systems."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType, Money
from app.models.base import IdMixin, TimestampMixin, enum_col
from app.schemas.enums import (
    BillingStatus,
    InstallmentStatus,
    LineOfBusiness,
    PaymentMethod,
    PaymentPlan,
    PolicyStatus,
    RenewalOutcomeType,
    RiskTier,
    TransactionType,
)


class Policy(IdMixin, TimestampMixin, Base):
    __tablename__ = "policies"

    policy_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    # unique => re-running Policy Setup on the same quote can never create a duplicate policy
    quote_id: Mapped[str | None] = mapped_column(ForeignKey("quotes.id"), unique=True)
    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness), index=True)
    product_code: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(2), index=True)
    status: Mapped[PolicyStatus] = mapped_column(enum_col(PolicyStatus), index=True)
    risk_tier: Mapped[RiskTier] = mapped_column(enum_col(RiskTier), default=RiskTier.STANDARD)
    effective_date: Mapped[date] = mapped_column(Date())
    expiration_date: Mapped[date] = mapped_column(Date(), index=True)
    original_inception_date: Mapped[date] = mapped_column(Date())
    term_months: Mapped[int] = mapped_column(Integer, default=12)
    coverages: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    insured_risks: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    endorsements: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    discounts: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    additional_interests: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)  # mortgagee/lienholder
    total_premium: Mapped[float] = mapped_column(Money)
    prior_term_premium: Mapped[float | None] = mapped_column(Money)
    renewal_premium: Mapped[float | None] = mapped_column(Money)  # proposed renewal premium
    payment_plan: Mapped[PaymentPlan] = mapped_column(enum_col(PaymentPlan))
    renewal_count: Mapped[int] = mapped_column(Integer, default=0)
    telematics_enrolled: Mapped[bool] = mapped_column(Boolean, default=False)
    documents: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    producer_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"))
    issued_at: Mapped[datetime | None] = mapped_column(DateTime())
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime())
    cancellation_reason: Mapped[str | None] = mapped_column(String(120))


class BillingAccount(IdMixin, TimestampMixin, Base):
    __tablename__ = "billing_accounts"

    account_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    policy_id: Mapped[str] = mapped_column(ForeignKey("policies.id"), unique=True)
    payment_plan: Mapped[PaymentPlan] = mapped_column(enum_col(PaymentPlan))
    payment_method: Mapped[PaymentMethod] = mapped_column(enum_col(PaymentMethod))
    autopay_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[BillingStatus] = mapped_column(enum_col(BillingStatus), index=True)
    total_billed: Mapped[float] = mapped_column(Money, default=0)
    total_paid: Mapped[float] = mapped_column(Money, default=0)
    balance_due: Mapped[float] = mapped_column(Money, default=0)
    past_due_amount: Mapped[float] = mapped_column(Money, default=0)
    next_due_date: Mapped[date | None] = mapped_column(Date())
    grace_period_end: Mapped[date | None] = mapped_column(Date())
    nsf_count_12m: Mapped[int] = mapped_column(Integer, default=0)
    fee_waivers_used_12m: Mapped[int] = mapped_column(Integer, default=0)
    grace_extensions_used_12m: Mapped[int] = mapped_column(Integer, default=0)


class BillingInstallment(IdMixin, TimestampMixin, Base):
    __tablename__ = "billing_installments"
    __table_args__ = (UniqueConstraint("billing_account_id", "installment_number"),)

    billing_account_id: Mapped[str] = mapped_column(ForeignKey("billing_accounts.id"), index=True)
    installment_number: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date] = mapped_column(Date(), index=True)
    amount: Mapped[float] = mapped_column(Money)
    installment_fee: Mapped[float] = mapped_column(Money, default=0)
    status: Mapped[InstallmentStatus] = mapped_column(enum_col(InstallmentStatus))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime())


class BillingTransaction(IdMixin, TimestampMixin, Base):
    __tablename__ = "billing_transactions"

    billing_account_id: Mapped[str] = mapped_column(ForeignKey("billing_accounts.id"), index=True)
    transaction_type: Mapped[TransactionType] = mapped_column(enum_col(TransactionType))
    amount: Mapped[float] = mapped_column(Money)  # positive = increases balance (charge/fee); negative = credit
    description: Mapped[str] = mapped_column(String(200))
    posted_at: Mapped[datetime] = mapped_column(DateTime(), index=True)
    reference: Mapped[str | None] = mapped_column(String(60))


class RenewalOutcome(IdMixin, TimestampMixin, Base):
    """Historical renewal outcomes (training/benchmark signal for Agent 2)."""

    __tablename__ = "renewal_outcomes"

    policy_id: Mapped[str] = mapped_column(ForeignKey("policies.id"), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    term_end_date: Mapped[date] = mapped_column(Date())
    prior_premium: Mapped[float] = mapped_column(Money)
    offered_premium: Mapped[float] = mapped_column(Money)
    rate_change_pct: Mapped[float] = mapped_column(Float)
    churn_score_at_offer: Mapped[float | None] = mapped_column(Float)
    retention_offer: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    outcome: Mapped[RenewalOutcomeType] = mapped_column(enum_col(RenewalOutcomeType))
    notes: Mapped[str | None] = mapped_column(Text)
