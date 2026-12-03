"""CRM interactions, service cases and outbound notifications."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType
from app.models.base import IdMixin, TimestampMixin, enum_col
from app.schemas.enums import (
    Channel,
    CustomerIntent,
    Direction,
    InteractionType,
    NotificationStatus,
    Priority,
    ServiceCaseStatus,
)


class CRMInteraction(IdMixin, TimestampMixin, Base):
    __tablename__ = "crm_interactions"

    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("leads.id"), index=True)
    policy_id: Mapped[str | None] = mapped_column(ForeignKey("policies.id"))
    claim_id: Mapped[str | None] = mapped_column(ForeignKey("claims.id"))
    channel: Mapped[Channel] = mapped_column(enum_col(Channel))
    direction: Mapped[Direction] = mapped_column(enum_col(Direction))
    interaction_type: Mapped[InteractionType] = mapped_column(enum_col(InteractionType), index=True)
    subject: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    sentiment: Mapped[float | None] = mapped_column(Float)  # -1..1
    intent: Mapped[CustomerIntent | None] = mapped_column(enum_col(CustomerIntent))
    handled_by: Mapped[str | None] = mapped_column(String(80))  # staff id or agent id
    occurred_at: Mapped[datetime] = mapped_column(DateTime(), index=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class ServiceCase(IdMixin, TimestampMixin, Base):
    __tablename__ = "service_cases"

    case_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    policy_id: Mapped[str | None] = mapped_column(ForeignKey("policies.id"))
    channel: Mapped[Channel] = mapped_column(enum_col(Channel))
    intent: Mapped[CustomerIntent] = mapped_column(enum_col(CustomerIntent))
    status: Mapped[ServiceCaseStatus] = mapped_column(enum_col(ServiceCaseStatus), index=True)
    priority: Mapped[Priority] = mapped_column(enum_col(Priority), default=Priority.NORMAL)
    summary: Mapped[str] = mapped_column(Text)
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    sentiment: Mapped[float | None] = mapped_column(Float)
    assigned_to: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"))
    resolution: Mapped[str | None] = mapped_column(Text)
    opened_at: Mapped[datetime] = mapped_column(DateTime())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime())


class Notification(IdMixin, TimestampMixin, Base):
    """Outbound comms log. `idempotency_key` prevents duplicate welcome kits/acks on re-runs."""

    __tablename__ = "notifications"

    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    policy_id: Mapped[str | None] = mapped_column(ForeignKey("policies.id"))
    claim_id: Mapped[str | None] = mapped_column(ForeignKey("claims.id"))
    channel: Mapped[Channel] = mapped_column(enum_col(Channel))
    template: Mapped[str] = mapped_column(String(60))
    recipient: Mapped[str] = mapped_column(String(160))
    subject: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[NotificationStatus] = mapped_column(enum_col(NotificationStatus))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime())
