"""Claims core system and SIU (watchlist, fraud alerts, investigation cases)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType, Money
from app.models.base import IdMixin, TimestampMixin, enum_col
from app.schemas.enums import (
    Channel,
    ClaimStatus,
    ComplexityTier,
    CoverageValidationStatus,
    FraudAlertStatus,
    FraudRiskClass,
    LineOfBusiness,
    LossCause,
    SeverityLevel,
    SIUCaseStatus,
    SIUDisposition,
    WatchlistEntityType,
    WatchlistSource,
)


class Claim(IdMixin, TimestampMixin, Base):
    __tablename__ = "claims"

    claim_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    policy_id: Mapped[str] = mapped_column(ForeignKey("policies.id"), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    line_of_business: Mapped[LineOfBusiness] = mapped_column(enum_col(LineOfBusiness))
    loss_date: Mapped[date] = mapped_column(Date(), index=True)
    reported_at: Mapped[datetime] = mapped_column(DateTime())
    report_channel: Mapped[Channel] = mapped_column(enum_col(Channel))
    loss_cause: Mapped[LossCause] = mapped_column(enum_col(LossCause), index=True)
    loss_description: Mapped[str] = mapped_column(Text)
    loss_location: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    involved_parties: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    injuries_reported: Mapped[bool] = mapped_column(Boolean, default=False)
    injury_details: Mapped[str | None] = mapped_column(Text)
    police_report_number: Mapped[str | None] = mapped_column(String(40))
    vin: Mapped[str | None] = mapped_column(String(17), index=True)
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)  # photo metadata incl. hash
    provider_ids: Mapped[list[str]] = mapped_column(JSONType, default=list)  # service_providers.id
    attorney_represented: Mapped[bool] = mapped_column(Boolean, default=False)
    estimated_loss_amount: Mapped[float] = mapped_column(Money, default=0)
    reserve_amount: Mapped[float] = mapped_column(Money, default=0)
    paid_amount: Mapped[float] = mapped_column(Money, default=0)
    deductible: Mapped[float] = mapped_column(Money, default=0)
    coverage_validation_status: Mapped[CoverageValidationStatus | None] = mapped_column(enum_col(CoverageValidationStatus))
    status: Mapped[ClaimStatus] = mapped_column(enum_col(ClaimStatus), index=True)
    complexity_tier: Mapped[ComplexityTier | None] = mapped_column(enum_col(ComplexityTier))
    severity_level: Mapped[SeverityLevel | None] = mapped_column(enum_col(SeverityLevel))
    stp_eligible: Mapped[bool | None] = mapped_column(Boolean)
    fraud_score: Mapped[float | None] = mapped_column(Float)
    fraud_risk_classification: Mapped[FraudRiskClass | None] = mapped_column(enum_col(FraudRiskClass))
    payment_hold: Mapped[bool] = mapped_column(Boolean, default=False)
    assigned_adjuster_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"), index=True)
    catastrophe_code: Mapped[str | None] = mapped_column(String(20))
    subrogation_potential: Mapped[bool] = mapped_column(Boolean, default=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime())


class SIUWatchlistEntry(IdMixin, TimestampMixin, Base):
    __tablename__ = "siu_watchlist"

    entity_type: Mapped[WatchlistEntityType] = mapped_column(enum_col(WatchlistEntityType), index=True)
    entity_value: Mapped[str] = mapped_column(String(200))
    normalized_value: Mapped[str] = mapped_column(String(200), index=True)
    source: Mapped[WatchlistSource] = mapped_column(enum_col(WatchlistSource))
    reason: Mapped[str] = mapped_column(Text)
    risk_level: Mapped[FraudRiskClass] = mapped_column(enum_col(FraudRiskClass))
    reference_case: Mapped[str | None] = mapped_column(String(40))
    listed_on: Mapped[date] = mapped_column(Date())
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class FraudAlert(IdMixin, TimestampMixin, Base):
    __tablename__ = "fraud_alerts"

    claim_id: Mapped[str] = mapped_column(ForeignKey("claims.id"), index=True)
    fraud_score: Mapped[float] = mapped_column(Float)
    classification: Mapped[FraudRiskClass] = mapped_column(enum_col(FraudRiskClass))
    anomaly_findings: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    watchlist_matches: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    network_indicators: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    report_markdown: Mapped[str | None] = mapped_column(Text)
    status: Mapped[FraudAlertStatus] = mapped_column(enum_col(FraudAlertStatus), index=True)
    generated_by: Mapped[str] = mapped_column(String(80))


class SIUCase(IdMixin, TimestampMixin, Base):
    __tablename__ = "siu_cases"

    case_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    claim_id: Mapped[str] = mapped_column(ForeignKey("claims.id"), index=True)
    fraud_alert_id: Mapped[str | None] = mapped_column(ForeignKey("fraud_alerts.id"))
    investigator_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"))
    status: Mapped[SIUCaseStatus] = mapped_column(enum_col(SIUCaseStatus), index=True)
    disposition: Mapped[SIUDisposition | None] = mapped_column(enum_col(SIUDisposition))
    disposition_notes: Mapped[str | None] = mapped_column(Text)
    amount_saved: Mapped[float] = mapped_column(Money, default=0)  # "Fraud Blocked $"
    opened_at: Mapped[datetime] = mapped_column(DateTime())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime())
