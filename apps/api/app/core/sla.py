"""Underwriting SLA helpers (UW-GEN §5)."""
from __future__ import annotations

from datetime import datetime, timedelta

from app.schemas.enums import LineOfBusiness

COMMERCIAL = {LineOfBusiness.COMMERCIAL_AUTO, LineOfBusiness.COMMERCIAL_PROPERTY, LineOfBusiness.BUSINESS_OWNERS}


def add_business_days(start: datetime, days: int) -> datetime:
    current = start
    added = 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def submission_sla_days(lob: LineOfBusiness | str) -> int:
    return 5 if LineOfBusiness(lob) in COMMERCIAL else 2


def submission_sla_due(received_at: datetime, lob: LineOfBusiness | str) -> datetime:
    return add_business_days(received_at, submission_sla_days(lob))
