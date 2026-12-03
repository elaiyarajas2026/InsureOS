"""Human-in-the-loop approval queue (SPEC §5.2, GOV-AUTH §2, §6, §7).

An escalated run creates a PENDING task holding the agent's complete proposal (output, the actions it
wants to execute and the events it wants to emit). Nothing in the proposal has been executed. Resolving
the task:
* APPROVED - the agent executes the proposal as-is, in a new run linked to the original one;
* MODIFIED - the reviewer's replacement payload (`actions`, `events`, `output`) is executed instead;
* REJECTED - nothing is executed; the original run is marked REJECTED.
Every resolution writes an audit entry attributed to the reviewer and emits HITL_TASK_RESOLVED. The
reviewer's feedback is kept for the few-shot learning loop (GOV-AUTH §6).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.runtime import audit
from app.agents.runtime.events import bus
from app.core.numbering import next_number
from app.core.rules import HITL_REVIEW_SLA_HOURS
from app.db import get_sessionmaker
from app.models.base import new_id, utcnow
from app.models.governance import AgentRun, HITLTask, PlatformEvent
from app.models.party import StaffMember
from app.schemas.enums import AgentRunStatus, EventType, HITLStatus, Priority, StaffRole


class HITLError(RuntimeError):
    status_code = 400


class HITLNotFound(HITLError):
    status_code = 404


class HITLConflict(HITLError):
    status_code = 409


class HITLForbidden(HITLError):
    status_code = 403


async def create_task(
    session: AsyncSession, *, trace_id: str, run_id: str | None, agent_id: str, task_type: str, entity_type: str,
    entity_id: str, reason: str, proposed_action: dict[str, Any], confidence_score: float | None,
    financial_impact: float | None, assigned_role: StaffRole, priority: Priority = Priority.NORMAL,
) -> tuple[HITLTask, PlatformEvent]:
    """Create a PENDING task and its HITL_TASK_CREATED event (both inside the caller's transaction)."""
    now = utcnow()
    task = HITLTask(
        id=new_id(), task_number=await next_number(session, "hitl_task"), trace_id=trace_id, run_id=run_id,
        agent_id=agent_id, task_type=task_type, entity_type=entity_type, entity_id=entity_id, reason=reason,
        proposed_action=proposed_action, confidence_score=confidence_score, financial_impact=financial_impact,
        assigned_role=assigned_role, priority=priority, status=HITLStatus.PENDING,
        sla_due_at=now + timedelta(hours=HITL_REVIEW_SLA_HOURS[str(priority)]),
    )
    session.add(task)
    await session.flush()
    ev = await bus.emit(session, EventType.HITL_TASK_CREATED, source=agent_id, trace_id=trace_id,
                   entity_type="hitl_task", entity_id=task.id,
                   payload={"task_number": task.task_number, "task_type": task_type, "assigned_role": str(assigned_role),
                            "subject_entity_type": entity_type, "subject_entity_id": entity_id,
                            "source_run_id": run_id})
    return task, ev


@dataclass
class Resolution:
    task: HITLTask
    resume_run_id: str | None = None
    executed: list[dict[str, Any]] | None = None


async def resolve(task_id: str, *, decision: HITLStatus, reviewer_id: str, feedback: str | None = None,
                  modified_payload: dict[str, Any] | None = None) -> Resolution:
    from app.agents.registry import get_agent

    if decision == HITLStatus.PENDING:
        raise HITLError("decision must be APPROVED, MODIFIED or REJECTED")
    if decision == HITLStatus.MODIFIED and not modified_payload:
        raise HITLError("a MODIFIED decision requires modified_payload (GOV-AUTH §7)")

    sm = get_sessionmaker()
    async with sm() as session:
        task = (await session.execute(select(HITLTask).where(
            (HITLTask.id == task_id) | (HITLTask.task_number == task_id)).with_for_update())).scalar_one_or_none()
        if task is None:
            raise HITLNotFound(f"HITL task {task_id} not found")
        if task.status != HITLStatus.PENDING:
            raise HITLConflict(f"task {task.task_number} is already {task.status}")
        reviewer = await session.get(StaffMember, reviewer_id)
        if reviewer is None or not reviewer.active:
            raise HITLForbidden(f"reviewer {reviewer_id} is not an active staff member")
        if reviewer.role not in (task.assigned_role, StaffRole.SUPERVISOR):
            raise HITLForbidden(f"{reviewer.role} may not resolve a task assigned to {task.assigned_role} (GOV-AUTH §7)")

        final = None
        if decision == HITLStatus.APPROVED:
            final = dict(task.proposed_action)
        elif decision == HITLStatus.MODIFIED:
            final = {**task.proposed_action, **modified_payload}
        task.status, task.reviewer_id, task.reviewer_feedback = decision, reviewer_id, feedback
        task.final_payload, task.resolved_at = final, utcnow()
        if decision == HITLStatus.REJECTED and task.run_id:
            run = await session.get(AgentRun, task.run_id)
            if run is not None:
                run.status = AgentRunStatus.REJECTED
                run.completed_at = run.completed_at or utcnow()
        await audit.append(session, trace_id=task.trace_id or task.id, run_id=task.run_id, agent_id=task.agent_id,
                           actor=reviewer_id, action="HITL_RESOLVED", rationale=feedback,
                           inputs={"task_number": task.task_number, "task_type": task.task_type,
                                   "proposed_action": task.proposed_action},
                           output={"decision": str(decision), "final_payload": final},
                           confidence_score=task.confidence_score)
        ev = await bus.emit(session, EventType.HITL_TASK_RESOLVED, source=f"staff:{reviewer_id}", trace_id=task.trace_id,
                            entity_type="hitl_task", entity_id=task.id,
                            payload={"task_number": task.task_number, "decision": str(decision),
                                     "agent_id": task.agent_id, "subject_entity_type": task.entity_type,
                                     "subject_entity_id": task.entity_id, "source_run_id": task.run_id})
        await session.commit()
        event_ids = [ev.id]

    await bus.dispatch(event_ids)
    result = Resolution(task=task)
    if final is not None:
        agent = get_agent(task.agent_id)
        if agent is not None:
            resumed = await agent.execute_approved(task, final, reviewer_id)
            result.resume_run_id, result.executed = resumed.run_id, resumed.executed
            async with sm() as session:
                row = await session.get(HITLTask, task.id)
                row.resume_run_id = resumed.run_id
                if task.run_id and (orig := await session.get(AgentRun, task.run_id)) is not None:
                    orig.status = AgentRunStatus.COMPLETED
                await session.commit()
                result.task = row
    return result


async def feedback_examples(session: AsyncSession, agent_id: str, task_type: str | None = None,
                            limit: int = 5) -> list[dict[str, Any]]:
    """Recent human decisions for an agent, as few-shot examples (GOV-AUTH §6)."""
    stmt = (select(HITLTask).where(HITLTask.agent_id == agent_id, HITLTask.status != HITLStatus.PENDING)
            .order_by(HITLTask.resolved_at.desc()).limit(limit))
    if task_type:
        stmt = stmt.where(HITLTask.task_type == task_type)
    rows = (await session.execute(stmt)).scalars().all()
    return [{"task_number": t.task_number, "task_type": t.task_type, "reason": t.reason,
             "proposed": t.proposed_action.get("output"), "decision": str(t.status),
             "feedback": t.reviewer_feedback, "final": (t.final_payload or {}).get("output")} for t in rows]
