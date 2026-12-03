"""Billing engine helpers: installment schedules (SV-BIL §2)."""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date

from app.core import rules
from app.schemas.enums import PaymentPlan


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class ScheduledInstallment:
    installment_number: int
    due_date: date
    amount: float
    installment_fee: float


def build_installment_schedule(
    total_premium: float, plan: PaymentPlan, effective_date: date, *, autopay: bool = False, term_months: int = 12
) -> list[ScheduledInstallment]:
    """Split premium into equal installments; rounding remainder goes on the first installment."""
    n = rules.INSTALLMENT_COUNT[plan]
    step = term_months // n
    fee = rules.INSTALLMENT_FEE[plan]
    if plan is PaymentPlan.MONTHLY and autopay:
        fee = rules.INSTALLMENT_FEE_AUTOPAY_MONTHLY
    cents = round(total_premium * 100)
    base, remainder = divmod(cents, n)
    out = []
    for i in range(n):
        amt = (base + (remainder if i == 0 else 0)) / 100
        out.append(ScheduledInstallment(i + 1, add_months(effective_date, i * step), amt, fee))
    return out
