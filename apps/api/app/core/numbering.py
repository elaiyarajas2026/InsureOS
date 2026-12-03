"""Human-readable business identifiers backed by the portable `id_sequences` table."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.governance import IdSequence
from app.schemas.enums import LineOfBusiness

SEQUENCE_START = {
    "customer": 100001, "lead": 200001, "submission": 1, "quote": 1, "policy": 1, "billing_account": 1,
    "claim": 1, "siu_case": 1, "service_case": 1, "hitl_task": 1, "employee": 1001,
}


def fmt(kind: str, n: int, *, on: date | None = None, lob: LineOfBusiness | None = None, state: str | None = None) -> str:
    yy = f"{(on or date.today()).year % 100:02d}"
    match kind:
        case "customer":
            return f"CUST-{n:06d}"
        case "lead":
            return f"LEAD-{n:06d}"
        case "submission":
            return f"SUB-{yy}-{n:06d}"
        case "quote":
            return f"QTE-{yy}-{n:06d}"
        case "policy":
            from app.core.catalog import get_product

            assert lob is not None and state is not None
            prefix = get_product(lob).product_code.split("-")[0]
            return f"{prefix}-{state}-{n:07d}"
        case "billing_account":
            return f"BA-{n:07d}"
        case "claim":
            return f"CLM-{yy}-{n:06d}"
        case "siu_case":
            return f"SIU-{yy}-{n:05d}"
        case "service_case":
            return f"CS-{n:06d}"
        case "hitl_task":
            return f"HITL-{n:06d}"
        case "employee":
            return f"EMP-{n:04d}"
    raise ValueError(f"unknown sequence kind {kind!r}")


async def next_value(session: AsyncSession, kind: str) -> int:
    """Allocate the next value of a named sequence (row-locked on PostgreSQL)."""
    stmt = select(IdSequence).where(IdSequence.name == kind).with_for_update()
    seq = (await session.execute(stmt)).scalar_one_or_none()
    if seq is None:
        seq = IdSequence(name=kind, next_value=SEQUENCE_START.get(kind, 1))
        session.add(seq)
    value = seq.next_value
    seq.next_value = value + 1
    await session.flush()
    return value


async def next_number(session: AsyncSession, kind: str, **kw) -> str:
    return fmt(kind, await next_value(session, kind), **kw)
