"""CRM parties: customers, staff (reps/underwriters/adjusters/investigators) and service providers."""
from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import Boolean, Date, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType, Money
from app.models.base import IdMixin, TimestampMixin, enum_col
from app.schemas.enums import CreditTier, CustomerType, MaritalStatus, ProviderType, StaffRole, Channel


class Customer(IdMixin, TimestampMixin, Base):
    __tablename__ = "customers"

    customer_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    customer_type: Mapped[CustomerType] = mapped_column(enum_col(CustomerType), default=CustomerType.INDIVIDUAL)
    first_name: Mapped[str | None] = mapped_column(String(80))
    last_name: Mapped[str | None] = mapped_column(String(80))
    business_name: Mapped[str | None] = mapped_column(String(160))
    email: Mapped[str] = mapped_column(String(160), index=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    date_of_birth: Mapped[date | None] = mapped_column(Date())
    address_line1: Mapped[str] = mapped_column(String(160))
    city: Mapped[str] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(String(2), index=True)
    zip_code: Mapped[str] = mapped_column(String(10), index=True)
    marital_status: Mapped[MaritalStatus | None] = mapped_column(enum_col(MaritalStatus))
    household_size: Mapped[int] = mapped_column(Integer, default=1)
    dependents: Mapped[int] = mapped_column(Integer, default=0)
    occupation: Mapped[str | None] = mapped_column(String(80))
    annual_income: Mapped[float | None] = mapped_column(Money)
    homeowner: Mapped[bool] = mapped_column(Boolean, default=False)
    credit_tier: Mapped[CreditTier] = mapped_column(enum_col(CreditTier), default=CreditTier.GOOD)
    customer_since: Mapped[date] = mapped_column(Date())
    lifetime_value: Mapped[float] = mapped_column(Money, default=0)
    engagement_score: Mapped[float] = mapped_column(Float, default=50.0)  # 0-100
    preferred_channel: Mapped[Channel] = mapped_column(enum_col(Channel), default=Channel.EMAIL)
    life_events: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    tags: Mapped[list[str]] = mapped_column(JSONType, default=list)

    @property
    def display_name(self) -> str:
        if self.business_name:
            return self.business_name
        return f"{self.first_name or ''} {self.last_name or ''}".strip()


class StaffMember(IdMixin, TimestampMixin, Base):
    """Licensed producers, underwriters, adjusters, SIU investigators, specialists and supervisors."""

    __tablename__ = "staff_members"

    employee_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    role: Mapped[StaffRole] = mapped_column(enum_col(StaffRole), index=True)
    full_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(160), unique=True)
    territory: Mapped[str | None] = mapped_column(String(40))
    licensed_states: Mapped[list[str]] = mapped_column(JSONType, default=list)
    specialties: Mapped[list[str]] = mapped_column(JSONType, default=list)  # LOBs or claim types
    max_complexity: Mapped[str | None] = mapped_column(String(20))  # adjusters: ComplexityTier
    authority_limit: Mapped[float] = mapped_column(Money, default=0)  # payment/binding authority $
    capacity: Mapped[int] = mapped_column(Integer, default=25)
    current_workload: Mapped[int] = mapped_column(Integer, default=0)
    performance_score: Mapped[float] = mapped_column(Float, default=0.5)  # conversion / quality rate
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ServiceProvider(IdMixin, TimestampMixin, Base):
    """Body shops, clinics, attorneys, contractors referenced by claims (fraud-network nodes)."""

    __tablename__ = "service_providers"

    provider_type: Mapped[ProviderType] = mapped_column(enum_col(ProviderType), index=True)
    name: Mapped[str] = mapped_column(String(160))
    tax_id: Mapped[str] = mapped_column(String(20), index=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    address_line1: Mapped[str] = mapped_column(String(160))
    city: Mapped[str] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(String(2))
    zip_code: Mapped[str] = mapped_column(String(10))
    preferred_network: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
