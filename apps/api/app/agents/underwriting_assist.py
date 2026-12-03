"""Agent 9 - Underwriting Assist (SPEC §4.9).

Trigger: SUBMISSION_RECEIVED. Evaluates the submission against UW-GEN/UW-PA/UW-HO/UW-CL with the deterministic
guideline engine (every rule cited), retrieves the guideline text for the drafting step, checks the SLA clock,
rates the packages the underwriter approves, and drafts the risk summary and broker letter.

Governance (GOV-AUTH §2.2): approvals execute autonomously; DECLINE and REFER always go to a licensed
underwriter - the submission is routed to their queue immediately (interim action), but the decision record
and the broker letter are only executed after sign-off.
"""
from __future__ import annotations

from pydantic import BaseModel

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, Escalation, EventSpec, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.core import underwriting
from app.core.catalog import get_product
from app.core.quoting import PREMIUM_TOLERANCE_PCT
from app.knowledge.citations import cite
from app.models.base import new_id
from app.schemas.agents import GuidelineCitation, SLAStatus, UnderwritingInput, UnderwritingOutput
from app.schemas.enums import (
    AgentId,
    Channel,
    EventType,
    KBCategory,
    PackageTier,
    PaymentPlan,
    Priority,
    StaffRole,
    UWDecisionType,
)

SYSTEM = (
    "You are an underwriting assistant for a P&C insurer. Summarise the risk for the underwriter and, when the "
    "recommendation is DECLINE or REFER, draft the letter to the broker/applicant. Base every statement on the "
    "findings and guideline excerpts provided, cite guideline sections, and never state a final decision as made: "
    "a licensed underwriter signs off adverse decisions (GOV-AUTH §2.2)."
)
APPROVALS = (UWDecisionType.APPROVE, UWDecisionType.APPROVE_WITH_CONDITIONS)


class UWDraft(BaseModel):
    model_config = {"extra": "forbid"}
    comprehensive_risk_summary: str
    letter_draft: str | None = None


@register_agent
class UnderwritingAssistAgent(BaseInsuranceAgent):
    agent_id = AgentId.UNDERWRITING_ASSIST
    name = "Underwriting Assist"
    description = "Guideline-cited risk evaluation, SLA triage and decision drafting for new submissions."
    input_model = UnderwritingInput
    output_model = UnderwritingOutput
    allowed_tools = frozenset({"get_submission", "evaluate_risk_and_appetite", "retrieve_guidelines",
                               "monitor_submission_sla", "query_pricing_engine", "route_submission",
                               "record_uw_decision", "send_notification"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.UNDERWRITER
    default_entity_type = "submission"

    def entity_of(self, inp: UnderwritingInput):
        return "submission", inp.submission_id

    async def analyze(self, ctx: RunContext, inp: UnderwritingInput) -> AgentDecision:
        info = await ctx.call_tool("get_submission", submission_id=inp.submission_id)
        sub = info.submission
        lob = str(sub.line_of_business)
        ev = await ctx.call_tool("evaluate_risk_and_appetite", submission_id=sub.id,
                                 external_hazard_overrides=inp.external_hazard_overrides)
        sla = await ctx.call_tool("monitor_submission_sla", submission_id=sub.id)
        adverse = [f for f in ev.findings if f.outcome in ("REFER", "DECLINE")]
        focus = "; ".join(f.rule for f in adverse) or f"{lob} eligibility and appetite"
        hits = (await ctx.call_tool("retrieve_guidelines", query=focus, k=4, category=KBCategory.UNDERWRITING_GUIDELINES,
                                    line_of_business=sub.line_of_business)).hits

        rec: UWDecisionType = ev.recommendation
        approved = rec in APPROVALS
        rated, rated_by_plan, pricing_tier = {}, {}, None
        if approved:
            for plan in PaymentPlan:
                priced = await ctx.call_tool("query_pricing_engine", submission_id=sub.id, payment_plan=plan,
                                             min_deductibles=ev.min_deductibles)
                rated_by_plan[plan.value] = {p.package_tier.value: p.total_premium for p in priced.packages}
                if plan is PaymentPlan.MONTHLY:
                    rated = rated_by_plan[plan.value]
                    pricing_tier = next(p.risk_tier for p in priced.packages if p.package_tier is PackageTier.RECOMMENDED)
        risk_tier = underwriting.uw_risk_tier(pricing_tier, ev.risk_score, bool(adverse))

        cited = [GuidelineCitation(citation=f.citation, rule_summary=f"{f.rule}: {f.detail}",
                                   outcome=f.outcome) for f in ev.findings]
        citations = list(dict.fromkeys([f.citation for f in ev.findings] + [cite("UW-GEN §6"), cite("UW-GEN §5.1")]))
        if sla.status != "ON_TRACK":
            citations.append(cite("UW-GEN §5.2"))
        if not approved:
            citations.append(cite("GOV-AUTH §2.2"))

        product = get_product(sub.line_of_business).name
        addressee = sub.broker_name or info.customer_name
        examples = await ctx.few_shot("UW_DECLINE_SIGNOFF" if rec is UWDecisionType.DECLINE else None, limit=3)

        def mock_draft() -> UWDraft:
            lines = [f"{sub.submission_number} - {product}, {sub.state}; risk score {ev.risk_score:.0f}/100 "
                     f"({risk_tier.value}); recommendation {rec.value} ({ev.appetite_fit.value})."]
            if adverse:
                lines.append("Adverse findings: " + "; ".join(f"{f.detail} [{f.citation}]" for f in adverse) + ".")
            conds = [f for f in ev.findings if f.outcome == "CONDITION"]
            if conds:
                lines.append("Conditions: " + "; ".join(f"{f.condition} [{f.citation}]" for f in conds) + ".")
            sat = [f for f in ev.findings if f.outcome == "SATISFIED"]
            if sat:
                lines.append("Within guidelines: " + "; ".join(f.detail for f in sat[:6]) + ".")
            if rated:
                lines.append("Rated (monthly plan): " + ", ".join(f"{k} ${v:,.2f}" for k, v in rated.items()) + ".")
            if ev.data_gaps:
                lines.append("Data gaps: " + "; ".join(ev.data_gaps) + ".")
            lines.append(f"SLA {sla.status}: {sla.hours_remaining:.1f}h remaining; queue rank {sla.priority_rank} of "
                         f"{sla.open_queue_size}.")
            letter = None
            if rec is UWDecisionType.DECLINE:
                reasons = "\n".join(f"  - {f.detail} ({f.citation})" for f in adverse if f.outcome == "DECLINE")
                letter = (f"Dear {addressee},\n\nThank you for submitting {sub.submission_number} for {product} coverage. "
                          f"After review against our underwriting guidelines we are unable to offer coverage for this risk:\n"
                          f"{reasons}\n\nThis decision is based on the information provided. If any of it is inaccurate "
                          f"or has changed, please contact us and we will reconsider.\n\nSincerely,\nUnderwriting Department")
            elif rec is UWDecisionType.REFER:
                asks = "\n".join(f"  - {f.detail}: {f.condition or 'additional information for underwriter review'} "
                                 f"({f.citation})" for f in adverse)
                letter = (f"Dear {addressee},\n\nThank you for submission {sub.submission_number} ({product}). An "
                          f"underwriter is reviewing it. To complete the review, please provide:\n{asks}\n\nThe review "
                          f"clock pauses until the information is received (UW-GEN §5.1).\n\nSincerely,\nUnderwriting Department")
            return UWDraft(comprehensive_risk_summary=" ".join(lines), letter_draft=letter)

        excerpts = "\n".join(f"[{h.citation}] {h.content}" for h in hits)
        draft = (await ctx.generate(LLMTask(
            name="draft_uw_summary_and_letter", system=SYSTEM, output_model=UWDraft, mock=mock_draft,
            prompt=(f"Submission {sub.submission_number} ({product}, {sub.state}, channel {sub.channel}, addressee "
                    f"{addressee}). Recommendation {rec.value}, appetite {ev.appetite_fit.value}, risk score {ev.risk_score}, "
                    f"tier {risk_tier.value}.\nFindings: {[f.model_dump() for f in ev.findings]}\nRated premiums: {rated}\n"
                    f"SLA: {sla.model_dump(mode='json')}\nGuideline excerpts:\n{excerpts}\n"
                    f"Prior reviewer decisions (few-shot): {examples}\n"
                    "Return comprehensive_risk_summary, and letter_draft only for DECLINE or REFER.")))).output
        letter = draft.letter_draft if not approved else None

        decision_id = new_id()
        terms = {}
        if approved:
            terms = {"approved_package_tiers": [t.value for t in PackageTier], "min_deductibles": ev.min_deductibles,
                     "required_endorsements": ev.required_endorsements, "rated_premiums": rated,
                     "rated_premiums_by_plan": rated_by_plan, "premium_tolerance_pct": PREMIUM_TOLERANCE_PCT}
        audit_rationale = (
            f"Recommendation {rec.value} is the most severe outcome among {len(ev.findings)} guideline checks (UW-GEN §6): "
            + ("; ".join(f"{f.outcome} {f.citation}" for f in adverse) if adverse else "no referral or declination rule fired")
            + (f"; {len(ev.conditions)} condition(s)" if ev.conditions else "")
            + f". Risk score {ev.risk_score:.0f}, tier {risk_tier.value}.")
        output = UnderwritingOutput(
            submission_number=sub.submission_number, underwriting_recommendation=rec, appetite_fit=ev.appetite_fit,
            risk_tier=risk_tier, risk_score=ev.risk_score, cited_guidelines_and_appetite_rules=cited,
            conditions=ev.conditions, comprehensive_risk_summary=draft.comprehensive_risk_summary, letter_draft=letter,
            sla_status_and_aging_alert=SLAStatus(received_at=sla.received_at, sla_due_at=sla.sla_due_at,
                                                 hours_remaining=sla.hours_remaining, status=sla.status),
            submission_priority_rank=sla.priority_rank, decision_audit_rationale=audit_rationale,
            uw_decision_id=decision_id)

        interim = [ProposedAction(tool="route_submission", description="route to the underwriting queue",
                                  arguments={"submission_id": sub.id})]
        actions = [ProposedAction(
            tool="record_uw_decision", description=f"record {rec.value}",
            arguments={"decision_id": decision_id, "submission_id": sub.id, "decision": rec.value,
                       "appetite_fit": ev.appetite_fit.value, "risk_tier": risk_tier.value, "risk_score": ev.risk_score,
                       "approved_terms": terms, "conditions": ev.conditions,
                       "cited_guidelines": [c for c in citations if not c.startswith("GOV-")],
                       "rationale": audit_rationale, "letter_draft": letter, "decided_by": self.agent_id,
                       "is_final": True})]
        events: list[EventSpec] = []
        escalation = None
        if approved:
            events.append(EventSpec(event_type=EventType.RISK_APPROVED, entity_type="submission", entity_id=sub.id,
                                    payload={"uw_decision_id": decision_id, "submission_number": sub.submission_number,
                                             "decision": rec.value}))
        else:
            recipient = sub.broker_email or info.customer_email
            actions.append(ProposedAction(
                tool="send_notification", description=f"send the {rec.value.lower()} letter to {addressee}",
                arguments={"idempotency_key": f"uw-letter:{decision_id}", "channel": Channel.EMAIL.value,
                           "template": f"UW_{rec.value}", "recipient": recipient,
                           "subject": f"Submission {sub.submission_number}: "
                                      + ("declination" if rec is UWDecisionType.DECLINE else "information request"),
                           "body": letter or "", "customer_id": sub.customer_id}))
            late = sla.status != "ON_TRACK"
            escalation = Escalation(
                reason=(f"{rec.value} recommended ({'; '.join(f.citation for f in adverse)}): adverse underwriting actions "
                        "require licensed underwriter sign-off before any broker communication (GOV-AUTH §2.2)"),
                task_type="UW_DECLINE_SIGNOFF" if rec is UWDecisionType.DECLINE else "UW_REFERRAL",
                assigned_role=StaffRole.UNDERWRITER,
                priority=Priority.URGENT if sla.status == "BREACHED" else Priority.HIGH
                if rec is UWDecisionType.DECLINE or late else Priority.NORMAL)

        confidence = 0.94 - 0.05 * len(ev.data_gaps) - (0.03 if ev.watchlist_matches else 0)
        rationale = (f"{sub.submission_number}: {audit_rationale} SLA {sla.status} ({sla.hours_remaining:.1f}h left), "
                     f"queue rank {sla.priority_rank}/{sla.open_queue_size}.")
        return AgentDecision(output=output, rationale=rationale, confidence=round(confidence, 2), citations=citations,
                             interim_actions=interim, actions=actions, events=events, escalation=escalation,
                             entity_type="submission", entity_id=sub.id)
