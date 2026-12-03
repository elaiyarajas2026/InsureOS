"""Stand-in agents that exercise the Phase 2 runtime end-to-end (the real agents arrive in Phases 3-5).

They borrow real agent ids (the bus routes by id) but use small test contracts.
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, Escalation, EventSpec, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.schemas.enums import AgentId, EventType, LineOfBusiness, Priority, StaffRole


class ProbeInput(BaseModel):
    model_config = {"extra": "forbid"}
    customer_id: str
    confidence: float = Field(0.95, ge=0, le=1)
    notify_key: str = "probe-0001"
    payment_amount: float | None = None
    explicit_escalation: bool = False
    bogus_citation: bool = False
    misbehave: str | None = None  # "side_effect_in_analyze" | "forbidden_tool" | "crash"
    emit_submission_id: str | None = None


class ProbeOutput(BaseModel):
    model_config = {"extra": "forbid"}
    customer_number: str
    summary: str
    guideline: str


class Summary(BaseModel):
    summary: str


class ProbeAgent(BaseInsuranceAgent):
    agent_id = AgentId.LEAD_QUALIFICATION
    name = "Runtime probe (lead slot)"
    input_model = ProbeInput
    output_model = ProbeOutput
    allowed_tools = frozenset({"get_customer_profile", "retrieve_guidelines", "send_notification", "log_crm_interaction"})
    reviewer_role = StaffRole.SALES_REP
    max_auto_financial_impact = 25_000
    default_entity_type = "customer"

    def entity_of(self, inp):
        return "customer", inp.customer_id

    async def analyze(self, ctx: RunContext, inp: ProbeInput) -> AgentDecision:
        profile = await ctx.call_tool("get_customer_profile", customer_id=inp.customer_id)
        hits = (await ctx.call_tool("retrieve_guidelines", query="prior insurance lapse", k=2,
                                    line_of_business=LineOfBusiness.PERSONAL_AUTO)).hits
        if inp.misbehave == "side_effect_in_analyze":
            await ctx.call_tool("send_notification", idempotency_key="never-sent-01", channel="EMAIL", template="X",
                                recipient="x@example.com", body="x")
        if inp.misbehave == "forbidden_tool":
            await ctx.call_tool("rate_premium", {})
        if inp.misbehave == "crash":
            raise RuntimeError("boom")
        cust = profile.customer
        llm = await ctx.generate(LLMTask(
            name="probe_summary", system="Summarise the customer in one sentence.",
            prompt=f"Customer {cust.customer_number}, tenure {profile.tenure_years} years",
            output_model=Summary, mock=lambda: Summary(summary=f"{cust.customer_number} has "
                                                               f"{profile.active_policy_count} active policies")))
        citations = [hits[0].citation] + (["UW-XX §9.9 Does Not Exist"] if inp.bogus_citation else [])
        actions = [ProposedAction(tool="send_notification", description="welcome note",
                                  financial_impact=inp.payment_amount,
                                  arguments={"idempotency_key": inp.notify_key, "channel": "EMAIL", "template": "PROBE",
                                             "recipient": cust.email, "subject": "Hello", "body": llm.output.summary,
                                             "customer_id": cust.id})]
        events = []
        if inp.emit_submission_id:
            events.append(EventSpec(event_type=EventType.SUBMISSION_RECEIVED, entity_type="submission",
                                    entity_id=inp.emit_submission_id))
        return AgentDecision(
            output=ProbeOutput(customer_number=cust.customer_number, summary=llm.output.summary,
                               guideline=hits[0].citation),
            rationale=f"Profile loaded; guideline {hits[0].citation} applies.", confidence=inp.confidence,
            citations=citations, actions=actions, events=events, entity_type="customer", entity_id=cust.id,
            escalation=Escalation(reason="probe asked for review", task_type="PROBE_REVIEW", priority=Priority.URGENT)
            if inp.explicit_escalation else None,
        )


class FollowInput(BaseModel):
    model_config = {"extra": "forbid"}
    submission_id: str


class FollowOutput(BaseModel):
    model_config = {"extra": "forbid"}
    submission_id: str
    seen: bool


class FollowerAgent(BaseInsuranceAgent):
    """Subscribed to SUBMISSION_RECEIVED through the real bus wiring (underwriting slot)."""

    agent_id = AgentId.UNDERWRITING_ASSIST
    name = "Runtime follower (underwriting slot)"
    input_model = FollowInput
    output_model = FollowOutput
    allowed_tools = frozenset()

    async def analyze(self, ctx: RunContext, inp: FollowInput) -> AgentDecision:
        return AgentDecision(output=FollowOutput(submission_id=inp.submission_id, seen=True), rationale="received",
                             confidence=0.99, entity_type="submission", entity_id=inp.submission_id)
