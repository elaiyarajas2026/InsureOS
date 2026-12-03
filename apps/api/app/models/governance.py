"""Agent runtime governance: event bus log, agent runs, immutable audit ledger, HITL tasks, sequences."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, JSONType
from app.models.base import IdMixin, TimestampMixin, enum_col, utcnow
from app.schemas.enums import AgentRunStatus, EventStatus, EventType, HITLStatus, Priority, StaffRole


class IdSequence(Base):
    """Portable counters for human-readable business numbers (policy/claim/quote numbers)."""

    __tablename__ = "id_sequences"

    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    next_value: Mapped[int] = mapped_column(Integer, default=1)


class PlatformEvent(IdMixin, Base):
    __tablename__ = "platform_events"

    event_type: Mapped[EventType] = mapped_column(enum_col(EventType), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(36), index=True)
    source: Mapped[str] = mapped_column(String(80))  # agent id, "api", "scheduler", "seed"
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[EventStatus] = mapped_column(enum_col(EventStatus), default=EventStatus.EMITTED)
    dispatch_log: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)  # one entry per subscriber
    error: Mapped[str | None] = mapped_column(Text)
    emitted_at: Mapped[datetime] = mapped_column(DateTime(), default=utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime())


class AgentRun(IdMixin, Base):
    __tablename__ = "agent_runs"
    # Same (agent, idempotency key) => the stored result is returned instead of re-executing (SPEC §7 reliability).
    __table_args__ = (UniqueConstraint("agent_id", "idempotency_key"),)

    trace_id: Mapped[str] = mapped_column(String(36), index=True)
    parent_run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"))
    agent_id: Mapped[str] = mapped_column(String(60), index=True)
    trigger: Mapped[str] = mapped_column(String(80))
    idempotency_key: Mapped[str | None] = mapped_column(String(160))
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    status: Mapped[AgentRunStatus] = mapped_column(enum_col(AgentRunStatus), index=True)
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    output_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    rationale: Mapped[str | None] = mapped_column(Text)
    confidence_score: Mapped[float | None] = mapped_column(Float)
    llm_provider: Mapped[str | None] = mapped_column(String(40))
    llm_model: Mapped[str | None] = mapped_column(String(80))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    escalation_reason: Mapped[str | None] = mapped_column(Text)
    hitl_task_id: Mapped[str | None] = mapped_column(String(36), index=True)
    llm_fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(), default=utcnow, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime())


class AgentAuditLog(IdMixin, Base):
    """Append-only, hash-chained audit ledger (tamper-evident: entry_hash covers prev_hash)."""

    __tablename__ = "agent_audit_logs"
    __table_args__ = (UniqueConstraint("sequence_no"),)

    sequence_no: Mapped[int] = mapped_column(Integer, index=True)
    trace_id: Mapped[str] = mapped_column(String(36), index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(60), index=True)
    actor: Mapped[str] = mapped_column(String(80))  # agent id, or staff id for human HITL decisions
    action: Mapped[str] = mapped_column(String(60))  # RUN_COMPLETED, RUN_ESCALATED, RUN_FAILED, HITL_RESOLVED, ACTIONS_EXECUTED
    rationale: Mapped[str | None] = mapped_column(Text)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)  # PII-masked
    tools_called: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    output: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    confidence_score: Mapped[float | None] = mapped_column(Float)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    prev_hash: Mapped[str] = mapped_column(String(64))
    entry_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), default=utcnow)


class HITLTask(IdMixin, TimestampMixin, Base):
    __tablename__ = "hitl_tasks"

    task_number: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    trace_id: Mapped[str | None] = mapped_column(String(36), index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"))
    agent_id: Mapped[str] = mapped_column(String(60), index=True)
    task_type: Mapped[str] = mapped_column(String(60))  # UW_DECLINE_SIGNOFF, RETENTION_DISCOUNT, ...
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(36), index=True)
    reason: Mapped[str] = mapped_column(Text)
    proposed_action: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    confidence_score: Mapped[float | None] = mapped_column(Float)
    financial_impact: Mapped[float | None] = mapped_column(Float)
    assigned_role: Mapped[StaffRole] = mapped_column(enum_col(StaffRole))
    priority: Mapped[Priority] = mapped_column(enum_col(Priority), default=Priority.NORMAL)
    status: Mapped[HITLStatus] = mapped_column(enum_col(HITLStatus), default=HITLStatus.PENDING, index=True)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey("staff_members.id"))
    reviewer_feedback: Mapped[str | None] = mapped_column(Text)
    final_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime())
    resume_run_id: Mapped[str | None] = mapped_column(String(36))  # run that executed the approved actions
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime())
