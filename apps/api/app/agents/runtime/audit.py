"""Immutable, hash-chained audit ledger (SPEC §7: one entry per decision, tamper-evident).

entry_hash = sha256(canonical_json(fields) + prev_hash). Changing any stored field, deleting a row or
re-ordering rows breaks the chain, which `verify_chain` reports. ORM-level guards also refuse UPDATE and
DELETE of ledger rows so application code cannot rewrite history by accident.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.runtime.pii import mask_pii
from app.core.numbering import next_value
from app.models.base import new_id, utcnow
from app.models.governance import AgentAuditLog

GENESIS_HASH = "0" * 64
HASHED_FIELDS = ("sequence_no", "trace_id", "run_id", "agent_id", "actor", "action", "rationale", "inputs",
                 "tools_called", "output", "confidence_score", "latency_ms", "created_at")


class AuditImmutableError(RuntimeError):
    pass


@event.listens_for(AgentAuditLog, "before_update")
def _no_update(_mapper, _conn, target):
    raise AuditImmutableError(f"audit entry {target.sequence_no} is immutable")


@event.listens_for(AgentAuditLog, "before_delete")
def _no_delete(_mapper, _conn, target):
    raise AuditImmutableError(f"audit entry {target.sequence_no} cannot be deleted")


def _canonical(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def compute_hash(fields: dict[str, Any], prev_hash: str) -> str:
    body = json.dumps({k: _canonical(fields.get(k)) for k in HASHED_FIELDS}, sort_keys=True, default=str,
                      separators=(",", ":"))
    return hashlib.sha256((body + prev_hash).encode()).hexdigest()


def _jsonable(value: Any) -> Any:
    """Round-trip through JSON so the hashed form equals what the DB returns later."""
    return json.loads(json.dumps(value, default=str))


async def append(
    session: AsyncSession, *, trace_id: str, agent_id: str, action: str, actor: str | None = None,
    run_id: str | None = None, rationale: str | None = None, inputs: dict[str, Any] | None = None,
    tools_called: list[dict[str, Any]] | None = None, output: dict[str, Any] | None = None,
    confidence_score: float | None = None, latency_ms: int | None = None,
) -> AgentAuditLog:
    """Append one ledger entry inside the caller's transaction (it commits or rolls back with the decision)."""
    seq = await next_value(session, "audit_log")  # row lock on Postgres serialises writers -> linear chain
    prev = (await session.execute(
        select(AgentAuditLog.entry_hash).where(AgentAuditLog.sequence_no < seq)
        .order_by(AgentAuditLog.sequence_no.desc()).limit(1))).scalar_one_or_none() or GENESIS_HASH
    fields = {
        "sequence_no": seq, "trace_id": trace_id, "run_id": run_id, "agent_id": agent_id, "actor": actor or agent_id,
        "action": action, "rationale": mask_pii(rationale) if rationale else None,
        "inputs": _jsonable(mask_pii(inputs or {})), "tools_called": _jsonable(mask_pii(tools_called or [])),
        "output": _jsonable(mask_pii(output or {})),
        "confidence_score": None if confidence_score is None else round(float(confidence_score), 6),
        "latency_ms": latency_ms, "created_at": utcnow(),
    }
    entry = AgentAuditLog(id=new_id(), prev_hash=prev, entry_hash=compute_hash(fields, prev), **fields)
    session.add(entry)
    await session.flush()
    return entry


@dataclass
class ChainReport:
    valid: bool
    entries_checked: int
    first_invalid_sequence: int | None = None
    reason: str | None = None
    head_hash: str = GENESIS_HASH


async def verify_chain(session: AsyncSession, batch: int = 1000) -> ChainReport:
    prev, count, expected_seq = GENESIS_HASH, 0, None
    last_seq = -1
    while True:
        rows = (await session.execute(select(AgentAuditLog).where(AgentAuditLog.sequence_no > last_seq)
                                      .order_by(AgentAuditLog.sequence_no).limit(batch))).scalars().all()
        if not rows:
            break
        for row in rows:
            if expected_seq is not None and row.sequence_no != expected_seq:
                return ChainReport(False, count, row.sequence_no, f"gap in sequence (expected {expected_seq})", prev)
            if row.prev_hash != prev:
                return ChainReport(False, count, row.sequence_no, "prev_hash does not match previous entry", prev)
            fields = {k: getattr(row, k) for k in HASHED_FIELDS}
            if compute_hash(fields, prev) != row.entry_hash:
                return ChainReport(False, count, row.sequence_no, "entry contents do not match entry_hash", prev)
            prev, count, expected_seq, last_seq = row.entry_hash, count + 1, row.sequence_no + 1, row.sequence_no
    return ChainReport(True, count, head_hash=prev)
