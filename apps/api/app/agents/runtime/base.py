"""BaseInsuranceAgent: the governed execution loop every InsureOS agent runs in (SPEC §5, §7).

A run is a LangGraph state machine:

    prepare -> analyze -> validate -> govern --(auto)------> act -------> finalize
                                            \\--(escalate)-> escalate --/

* analyze   - subclass logic: reads data through tools, consults the KB and the LLM, and returns an
              AgentDecision (output, rationale, confidence, citations, proposed actions/events).
              State-changing tools are blocked here.
* validate  - the output must satisfy the agent's output contract; citations must exist in the KB.
* govern    - confidence < threshold, an explicit escalation, or a financial impact above the agent's
              authority routes to a human (GOV-AUTH §2).
* act       - executes the proposed actions through the tool registry and emits the events.
* escalate  - creates a HITL task holding the proposal; nothing is executed.
* finalize  - writes the run record and one hash-chained audit entry, commits atomically.
After commit the emitted events are dispatched to subscribed agents (outbox pattern).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.runtime import audit, hitl
from app.agents.runtime.events import bus
from app.agents.runtime.llm import LLMResult, LLMTask, StructuredLLM, get_llm
from app.agents.runtime.tools import ToolContext
from app.config import get_settings
from app.db import get_sessionmaker
from app.models.base import new_id, utcnow
from app.models.governance import AgentRun, HITLTask
from app.models.knowledge import KBChunk
from app.schemas.agents import AgentResult
from app.schemas.enums import AgentId, AgentRunStatus, EventType, Priority, StaffRole

log = logging.getLogger("insureos.agents")


# ============================================================== decision model
class ProposedAction(BaseModel):
    """A state-changing tool call the agent wants executed (immediately, or after approval)."""

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    financial_impact: float | None = None


class EventSpec(BaseModel):
    event_type: EventType
    entity_type: str | None = None
    entity_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class Escalation(BaseModel):
    reason: str
    task_type: str
    assigned_role: StaffRole | None = None
    priority: Priority = Priority.NORMAL
    financial_impact: float | None = None


class AgentDecision(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    output: BaseModel
    rationale: str
    confidence: float = Field(ge=0, le=1)
    citations: list[str] = Field(default_factory=list)
    actions: list[ProposedAction] = Field(default_factory=list)
    events: list[EventSpec] = Field(default_factory=list)
    # Executed on BOTH routes, before the gate's outcome is applied (e.g. routing a submission to a human queue).
    # Only tools marked `safe_before_approval` are allowed here.
    interim_actions: list[ProposedAction] = Field(default_factory=list)
    escalation: Escalation | None = None
    entity_type: str | None = None
    entity_id: str | None = None


class AgentRunError(RuntimeError):
    def __init__(self, message: str, run_id: str, trace_id: str):
        super().__init__(message)
        self.run_id, self.trace_id = run_id, trace_id


# ============================================================== run context / graph state
@dataclass
class RunContext:
    agent: BaseInsuranceAgent
    session: AsyncSession
    run: AgentRun
    tools: ToolContext
    llm: StructuredLLM
    started: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_fallback_used: bool = False
    llm_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def trace_id(self) -> str:
        return self.run.trace_id

    async def call_tool(self, name: str, args: dict[str, Any] | BaseModel | None = None, **kw: Any) -> Any:
        return await self.tools.call(name, args, **kw)

    async def generate[T: BaseModel](self, task: LLMTask[T]) -> LLMResult[T]:
        res = await self.llm.generate(task)
        self.prompt_tokens += res.prompt_tokens
        self.completion_tokens += res.completion_tokens
        self.llm_fallback_used |= res.fallback_used
        self.llm_errors.extend(res.errors)
        return res

    async def few_shot(self, task_type: str | None = None, limit: int = 3) -> list[dict[str, Any]]:
        return await hitl.feedback_examples(self.session, self.agent.agent_id, task_type, limit)


class GraphState(TypedDict, total=False):
    input: BaseModel
    decision: AgentDecision
    route: str
    escalation_reason: str | None
    hitl_task_id: str | None
    executed: list[dict[str, Any]]
    event_ids: list[str]


@dataclass
class ExecutionResult:
    run_id: str
    executed: list[dict[str, Any]]
    event_ids: list[str]


# ============================================================== base agent
class BaseInsuranceAgent:
    agent_id: ClassVar[str]
    name: ClassVar[str]
    description: ClassVar[str] = ""
    input_model: ClassVar[type[BaseModel]]
    output_model: ClassVar[type[BaseModel]]
    allowed_tools: ClassVar[frozenset[str]] = frozenset()
    system_prompt: ClassVar[str] = ""
    reviewer_role: ClassVar[StaffRole] = StaffRole.SUPERVISOR
    # Highest financial impact this agent may execute without a human (None = no monetary authority limit).
    max_auto_financial_impact: ClassVar[float | None] = None
    default_entity_type: ClassVar[str | None] = None

    _graph = None

    # ---------------------------------------------------------- subclass hooks
    async def analyze(self, ctx: RunContext, inp: BaseModel) -> AgentDecision:  # pragma: no cover - abstract
        raise NotImplementedError

    def entity_of(self, inp: BaseModel) -> tuple[str | None, str | None]:
        return self.default_entity_type, None

    async def on_executed(self, ctx: RunContext, output: BaseModel, executed: list[dict[str, Any]]) -> BaseModel:
        """Complete the output with values only known after execution (numbers allocated by core systems).

        Called after the act phase and after a human-approved proposal is executed. Default: unchanged.
        """
        return output

    async def on_escalated(self, ctx: RunContext, output: BaseModel, task: HITLTask,
                           interim: list[dict[str, Any]]) -> BaseModel:
        """Complete the output of an escalated run (e.g. the HITL task id or a case opened by an interim action).

        The returned output is stored on the run and becomes the proposal the reviewer approves. Default: unchanged.
        """
        return output

    # ---------------------------------------------------------- governance threshold
    @property
    def confidence_threshold(self) -> float:
        return get_settings().hitl_confidence_threshold

    def escalation_for(self, decision: AgentDecision) -> Escalation | None:
        if decision.escalation is not None:
            return decision.escalation
        if decision.confidence < self.confidence_threshold:
            return Escalation(reason=f"confidence {decision.confidence:.2f} below threshold "
                                     f"{self.confidence_threshold:.2f} (GOV-AUTH §2.1)",
                              task_type="LOW_CONFIDENCE_REVIEW")
        if self.max_auto_financial_impact is not None:
            impact = max((a.financial_impact or 0 for a in decision.actions), default=0)
            if impact >= self.max_auto_financial_impact:
                return Escalation(reason=f"financial impact ${impact:,.2f} at or above autonomous authority "
                                         f"${self.max_auto_financial_impact:,.2f} (GOV-AUTH §2.3)",
                                  task_type="HIGH_FINANCIAL_IMPACT", financial_impact=impact, priority=Priority.HIGH)
        return None

    # ---------------------------------------------------------- graph
    @classmethod
    def graph(cls):
        if cls.__dict__.get("_graph") is None:
            g = StateGraph(GraphState)
            g.add_node("prepare", _prepare)
            g.add_node("analyze", _analyze)
            g.add_node("validate", _validate)
            g.add_node("govern", _govern)
            g.add_node("act", _act)
            g.add_node("escalate", _escalate)
            g.add_edge(START, "prepare")
            g.add_edge("prepare", "analyze")
            g.add_edge("analyze", "validate")
            g.add_edge("validate", "govern")
            g.add_conditional_edges("govern", lambda s: s["route"], {"act": "act", "escalate": "escalate"})
            g.add_edge("act", END)
            g.add_edge("escalate", END)
            cls._graph = g.compile()
        return cls._graph

    # ---------------------------------------------------------- public entrypoint
    async def run(self, data: dict[str, Any] | BaseModel, *, trigger: str = "api", trace_id: str | None = None,
                  parent_run_id: str | None = None, idempotency_key: str | None = None) -> AgentResult:
        inp = self.input_model.model_validate(data.model_dump() if isinstance(data, BaseModel) else data)
        trace_id = trace_id or new_id()
        sm = get_sessionmaker()

        # 1. register the run (committed first, so a crash still leaves a FAILED/RUNNING trail)
        async with sm() as session:
            if idempotency_key:
                existing = (await session.execute(select(AgentRun).where(
                    AgentRun.agent_id == self.agent_id, AgentRun.idempotency_key == idempotency_key))).scalar_one_or_none()
                if existing is not None and existing.status != AgentRunStatus.FAILED:
                    return self._result_from_run(existing)
            else:
                existing = None
            entity_type, entity_id = self.entity_of(inp)
            if existing is not None:  # retry of a failed run reuses its row
                run = existing
                run.status, run.error, run.started_at, run.completed_at = AgentRunStatus.RUNNING, None, utcnow(), None
                run.input_payload, run.trigger = inp.model_dump(mode="json"), trigger
            else:
                run = AgentRun(id=new_id(), trace_id=trace_id, parent_run_id=parent_run_id, agent_id=self.agent_id,
                               trigger=trigger, idempotency_key=idempotency_key, entity_type=entity_type,
                               entity_id=entity_id, status=AgentRunStatus.RUNNING,
                               input_payload=inp.model_dump(mode="json"), started_at=utcnow())
                session.add(run)
            try:
                await session.commit()
            except IntegrityError:  # concurrent delivery with the same idempotency key won the race
                await session.rollback()
                winner = (await session.execute(select(AgentRun).where(
                    AgentRun.agent_id == self.agent_id, AgentRun.idempotency_key == idempotency_key))).scalar_one()
                return self._result_from_run(winner)
            run_id, trace_id = run.id, run.trace_id

        # 2. execute the graph in one transaction
        started = time.perf_counter()
        async with sm() as session:
            run = await session.get(AgentRun, run_id)
            llm = get_llm()
            ctx = RunContext(self, session, run, ToolContext(session, trace_id, self.agent_id, run_id,
                                                             frozenset(self.allowed_tools)), llm, started)
            try:
                state = await self.graph().ainvoke({"input": inp}, config={"configurable": {"ctx": ctx}})
                result = await self._finalize(ctx, state)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                await self._record_failure(run_id, trace_id, inp.model_dump(mode="json"), ctx, exc)
                raise AgentRunError(f"{self.agent_id} failed: {type(exc).__name__}: {exc}", run_id, trace_id) from exc

        # 3. outbox dispatch after commit
        await bus.dispatch(state.get("event_ids", []))
        return result

    # ---------------------------------------------------------- finalize / failure
    async def _finalize(self, ctx: RunContext, state: GraphState) -> AgentResult:
        d: AgentDecision = state["decision"]
        run = ctx.run
        escalated = state["route"] == "escalate"
        latency = int((time.perf_counter() - ctx.started) * 1000)
        result = AgentResult[self.output_model](
            agent_id=AgentId(self.agent_id),
            trace_id=run.trace_id, run_id=run.id, output=d.output, rationale=d.rationale,
            confidence_score=round(d.confidence, 4), tools_called=list(ctx.tools.records), citations=d.citations,
            requires_human_approval=escalated, hitl_task_id=state.get("hitl_task_id"),
            escalation_reason=state.get("escalation_reason"), emitted_events=state.get("event_ids", []),
            latency_ms=latency,
        )
        envelope = result.model_dump(mode="json")
        envelope["agent_id"] = self.agent_id
        envelope["executed_actions"] = state.get("executed", [])
        envelope["warnings"] = ctx.warnings
        run.status = AgentRunStatus.PENDING_APPROVAL if escalated else AgentRunStatus.COMPLETED
        run.output_payload, run.rationale, run.confidence_score = envelope, d.rationale, d.confidence
        run.entity_type = d.entity_type or run.entity_type
        run.entity_id = d.entity_id or run.entity_id
        run.llm_provider, run.llm_model = ctx.llm.provider, ctx.llm.model
        run.prompt_tokens, run.completion_tokens = ctx.prompt_tokens, ctx.completion_tokens
        run.llm_fallback_used = ctx.llm_fallback_used
        run.escalation_reason, run.hitl_task_id = state.get("escalation_reason"), state.get("hitl_task_id")
        run.latency_ms, run.completed_at = latency, utcnow()
        await audit.append(
            ctx.session, trace_id=run.trace_id, run_id=run.id, agent_id=self.agent_id,
            action="RUN_ESCALATED" if escalated else "RUN_COMPLETED", rationale=d.rationale,
            inputs={"trigger": run.trigger, "input": run.input_payload},
            tools_called=[r.model_dump(mode="json") for r in ctx.tools.records],
            output={"output": d.output.model_dump(mode="json"), "citations": d.citations,
                    "proposed_actions": [a.model_dump(mode="json") for a in d.actions],
                    "executed_actions": state.get("executed", []), "hitl_task_id": state.get("hitl_task_id"),
                    "escalation_reason": state.get("escalation_reason"), "llm_fallback_used": ctx.llm_fallback_used},
            confidence_score=d.confidence, latency_ms=latency,
        )
        return result

    async def _record_failure(self, run_id: str, trace_id: str, inputs: dict[str, Any], ctx: RunContext,
                              exc: Exception) -> None:
        log.exception("agent %s run %s failed", self.agent_id, run_id)
        async with get_sessionmaker()() as session:
            run = await session.get(AgentRun, run_id)
            run.status, run.error = AgentRunStatus.FAILED, f"{type(exc).__name__}: {exc}"[:2000]
            run.completed_at = utcnow()
            run.latency_ms = int((time.perf_counter() - ctx.started) * 1000)
            await audit.append(session, trace_id=trace_id, run_id=run_id, agent_id=self.agent_id, action="RUN_FAILED",
                               inputs={"trigger": run.trigger, "input": inputs},
                               tools_called=[r.model_dump(mode="json") for r in ctx.tools.records],
                               output={"error": run.error}, latency_ms=run.latency_ms)
            await session.commit()

    def _result_from_run(self, run: AgentRun) -> AgentResult:
        env = dict(run.output_payload or {})
        if not env:  # still RUNNING elsewhere: report the in-flight run
            raise AgentRunError(f"run {run.id} with this idempotency key is still {run.status}", run.id, run.trace_id)
        env.pop("executed_actions", None)
        env.pop("warnings", None)
        env["agent_id"] = AgentId(self.agent_id)
        return AgentResult[self.output_model].model_validate(env)

    # ---------------------------------------------------------- execution of approved proposals
    async def execute_actions(self, ctx: RunContext, actions: list[ProposedAction], events: list[EventSpec],
                              source_run_id: str) -> tuple[list[dict[str, Any]], list[str]]:
        ctx.tools.phase = "act"
        executed = []
        for action in actions:
            out = await ctx.call_tool(action.tool, action.arguments)
            executed.append({"tool": action.tool, "description": action.description,
                             "result": out.model_dump(mode="json") if isinstance(out, BaseModel) else out})
        event_ids = []
        for spec in events:
            ev = await bus.emit(ctx.session, spec.event_type, source=self.agent_id, trace_id=ctx.trace_id,
                                entity_type=spec.entity_type, entity_id=spec.entity_id,
                                payload={**spec.payload, "source_run_id": source_run_id})
            event_ids.append(ev.id)
        return executed, event_ids

    async def execute_approved(self, task: HITLTask, final_payload: dict[str, Any], reviewer_id: str) -> ExecutionResult:
        """Run the human-approved proposal as a new run linked to the escalated one (idempotent per task)."""
        actions = [ProposedAction.model_validate(a) for a in final_payload.get("actions", [])]
        events = [EventSpec.model_validate(e) for e in final_payload.get("events", [])]
        sm = get_sessionmaker()
        key = f"hitl:{task.id}"
        async with sm() as session:
            prior = (await session.execute(select(AgentRun).where(
                AgentRun.agent_id == self.agent_id, AgentRun.idempotency_key == key))).scalar_one_or_none()
            if prior is not None and prior.status == AgentRunStatus.COMPLETED:
                return ExecutionResult(prior.id, (prior.output_payload or {}).get("executed_actions", []), [])
            run = prior or AgentRun(id=new_id(), trace_id=task.trace_id or new_id(), parent_run_id=task.run_id,
                                    agent_id=self.agent_id, trigger=f"hitl:{task.status}", idempotency_key=key,
                                    entity_type=task.entity_type, entity_id=task.entity_id,
                                    status=AgentRunStatus.RUNNING, started_at=utcnow(),
                                    input_payload={"hitl_task_id": task.id, "task_number": task.task_number,
                                                   "reviewer_id": reviewer_id})
            session.add(run)
            await session.flush()
            started = time.perf_counter()
            ctx = RunContext(self, session, run, ToolContext(session, run.trace_id, self.agent_id, run.id,
                                                             frozenset(self.allowed_tools), phase="act"),
                             get_llm(), started)
            try:
                executed, event_ids = await self.execute_actions(ctx, actions, events, run.id)
                final_output = None
                if final_payload.get("output") is not None:
                    try:
                        proposed = self.output_model.model_validate(final_payload["output"])
                    except ValidationError as exc:
                        raise ValueError(f"approved output violates {self.output_model.__name__}: {exc}") from exc
                    final_output = (await self.on_executed(ctx, proposed, executed)).model_dump(mode="json")
                run.status, run.completed_at = AgentRunStatus.COMPLETED, utcnow()
                run.latency_ms = int((time.perf_counter() - started) * 1000)
                run.rationale = f"Executed proposal approved by {reviewer_id} on {task.task_number}"
                run.output_payload = {"executed_actions": executed, "final_payload": final_payload,
                                      "output": final_output, "emitted_events": event_ids}
                run.confidence_score = task.confidence_score
                await audit.append(session, trace_id=run.trace_id, run_id=run.id, agent_id=self.agent_id,
                                   actor=reviewer_id, action="ACTIONS_EXECUTED", rationale=run.rationale,
                                   inputs={"task_number": task.task_number, "decision": str(task.status)},
                                   tools_called=[r.model_dump(mode="json") for r in ctx.tools.records],
                                   output={"executed_actions": executed, "output": final_output,
                                           "emitted_events": event_ids},
                                   confidence_score=task.confidence_score, latency_ms=run.latency_ms)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                await self._record_failure(run.id, run.trace_id, run.input_payload, ctx, exc)
                raise AgentRunError(f"approved actions failed: {exc}", run.id, run.trace_id) from exc
        await bus.dispatch(event_ids)
        return ExecutionResult(run.id, executed, event_ids)


# ============================================================== graph nodes
def _ctx(config) -> RunContext:
    return config["configurable"]["ctx"]


async def _prepare(state: GraphState, config) -> GraphState:
    return {"executed": [], "event_ids": [], "hitl_task_id": None, "escalation_reason": None}


async def _analyze(state: GraphState, config) -> GraphState:
    ctx = _ctx(config)
    decision = await ctx.agent.analyze(ctx, state["input"])
    if not isinstance(decision, AgentDecision):
        raise TypeError(f"{ctx.agent.agent_id}.analyze must return AgentDecision")
    return {"decision": decision}


async def _validate(state: GraphState, config) -> GraphState:
    ctx = _ctx(config)
    d = state["decision"]
    try:  # enforce the agent's strict output contract (round-trip through JSON, extra=forbid)
        output = ctx.agent.output_model.model_validate_json(d.output.model_dump_json())
    except ValidationError as exc:
        raise ValueError(f"output violates {ctx.agent.output_model.__name__} contract: {exc}") from exc
    citations = list(dict.fromkeys(d.citations))
    if citations:
        known = set((await ctx.session.execute(select(KBChunk.citation).where(KBChunk.citation.in_(citations)))).scalars())
        unknown = [c for c in citations if c not in known]
        if unknown:
            ctx.warnings.append(f"dropped unknown citations: {unknown}")
            citations = [c for c in citations if c in known]
    return {"decision": d.model_copy(update={"output": output, "citations": citations})}


async def _govern(state: GraphState, config) -> GraphState:
    ctx = _ctx(config)
    esc = ctx.agent.escalation_for(state["decision"])
    if esc is None:
        return {"route": "act"}
    return {"route": "escalate", "escalation_reason": esc.reason}


async def _interim(ctx: RunContext, d: AgentDecision) -> list[dict[str, Any]]:
    from app.agents.runtime.tools import registry

    executed = []
    for action in d.interim_actions:
        spec = registry.get(action.tool)
        if spec.side_effects and not spec.safe_before_approval:
            raise PermissionError(f"interim action {action.tool!r} is not safe before approval (GOV-AUTH §2.1)")
        out = await ctx.call_tool(action.tool, action.arguments)
        executed.append({"tool": action.tool, "description": action.description, "interim": True,
                         "result": out.model_dump(mode="json") if isinstance(out, BaseModel) else out})
    return executed


async def _act(state: GraphState, config) -> GraphState:
    ctx = _ctx(config)
    d = state["decision"]
    interim = await _interim(ctx, d)
    executed, event_ids = await ctx.agent.execute_actions(ctx, d.actions, d.events, ctx.run.id)
    executed = interim + executed
    output = await ctx.agent.on_executed(ctx, d.output, executed)
    output = ctx.agent.output_model.model_validate_json(output.model_dump_json())
    return {"executed": executed, "event_ids": event_ids, "decision": d.model_copy(update={"output": output})}


async def _escalate(state: GraphState, config) -> GraphState:
    ctx = _ctx(config)
    d = state["decision"]
    interim = await _interim(ctx, d)
    esc = ctx.agent.escalation_for(d)
    assert esc is not None
    entity_type = d.entity_type or ctx.run.entity_type or "unknown"
    entity_id = d.entity_id or ctx.run.entity_id or ctx.run.id
    impact = esc.financial_impact
    if impact is None:
        impact = max((a.financial_impact or 0 for a in d.actions), default=0) or None
    task, created = await hitl.create_task(
        ctx.session, trace_id=ctx.trace_id, run_id=ctx.run.id, agent_id=ctx.agent.agent_id, task_type=esc.task_type,
        entity_type=entity_type, entity_id=entity_id, reason=esc.reason,
        proposed_action={"output": d.output.model_dump(mode="json"), "rationale": d.rationale,
                         "citations": d.citations, "actions": [a.model_dump(mode="json") for a in d.actions],
                         "events": [e.model_dump(mode="json") for e in d.events]},
        confidence_score=d.confidence, financial_impact=impact,
        assigned_role=esc.assigned_role or ctx.agent.reviewer_role, priority=esc.priority,
    )
    output = await ctx.agent.on_escalated(ctx, d.output, task, interim)
    if output is not d.output:  # values known only once the task / interim records exist (task id, case number)
        output = ctx.agent.output_model.model_validate_json(output.model_dump_json())
        task.proposed_action = {**task.proposed_action, "output": output.model_dump(mode="json")}
        d = d.model_copy(update={"output": output})
    # HITL_TASK_CREATED joins this run's outbox
    return {"hitl_task_id": task.id, "event_ids": [created.id], "executed": interim, "decision": d}
