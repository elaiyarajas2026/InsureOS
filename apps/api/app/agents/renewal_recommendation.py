"""Agent 2 - Renewal Recommendation (SPEC §4.2).

Trigger: RENEWAL_WINDOW_REACHED (the T-90/T-60/T-30 renewal sweep) or on demand. Scores churn risk with an
explainable model (PC-CAT §5.3) blended with the book's historical retention for the same rate-change band,
explains the premium change, assembles the retention offers the account qualifies for (PC-CAT §5.1) and follows
the outreach cadence (PC-CAT §5.4):

* LOW / MEDIUM risk: the automated renewal notice is scheduled for T-30 (or sent inside T-30) with any offers;
* HIGH risk: the automated notice is suppressed and the account becomes a HITL outreach task for a retention
  specialist - or for a Supervisor when the proposed discretionary credit exceeds the 10% authority
  (PC-CAT §5.2 / GOV-AUTH §3). Approval applies the credit to the renewal premium and sends the offer.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, Escalation, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.core import retention, rules
from app.core.catalog import get_product
from app.knowledge.citations import cite
from app.schemas.agents import RenewalInput, RenewalOutput
from app.schemas.enums import AgentId, Priority, StaffRole

SYSTEM = (
    "You are the Renewal Recommendation Agent of a P&C insurer. Write 3-5 short talking points for a retention "
    "specialist's save call: acknowledge the customer's experience, explain the premium change using only the "
    "drivers given, and present the offers with their exact savings. Never promise an offer that needs approval."
)


class TalkingPoints(BaseModel):
    points: list[str] = Field(min_length=1, max_length=6)


@register_agent
class RenewalRecommendationAgent(BaseInsuranceAgent):
    agent_id = AgentId.RENEWAL_RECOMMENDATION
    name = "Renewal Recommendation"
    description = "Churn scoring, premium-change analysis, retention offers and the T-90/60/30 outreach plan."
    input_model = RenewalInput
    output_model = RenewalOutput
    allowed_tools = frozenset({"get_renewal_context", "calculate_churn_propensity", "analyze_rate_change_impact",
                               "generate_retention_offers", "find_retention_specialist", "schedule_renewal_notice",
                               "apply_retention_offer", "send_notification", "log_crm_interaction"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.RETENTION_SPECIALIST
    max_auto_financial_impact = rules.HITL_HIGH_IMPACT_PREMIUM
    default_entity_type = "policy"

    def entity_of(self, inp: RenewalInput):
        return "policy", inp.policy_id

    async def analyze(self, ctx: RunContext, inp: RenewalInput) -> AgentDecision:
        c = await ctx.call_tool("get_renewal_context", policy_id=inp.policy_id)
        pol = c.policy
        churn = await ctx.call_tool("calculate_churn_propensity", policy_id=pol.id)
        impact = await ctx.call_tool("analyze_rate_change_impact", policy_id=pol.id)
        tier = churn.risk_tier
        offers = (await ctx.call_tool("generate_retention_offers", policy_id=pol.id, risk_tier=tier)).offers
        plan = retention.outreach_plan(tier, c.days_to_expiry, [retention.Offer(o.offer_code, o.description, o.discount_pct,
                                                                                o.premium_impact, o.citation or "",
                                                                                o.requires_supervisor_approval)
                                                                for o in offers], pol.expiration_date)
        window = inp.sweep_window if inp.sweep_window != "ON_DEMAND" else c.window
        citations = [cite("PC-CAT §5.3"), cite("PC-CAT §5.4")] + list(dict.fromkeys(o.citation for o in offers if o.citation))
        drivers = "; ".join(f"{x['driver']} ({x['points']:+.0f})" for x in churn.contributions[:6])
        base_rationale = (f"{pol.policy_number} renews in {c.days_to_expiry} days ({window}); premium "
                          f"${c.current_premium:,.2f} -> ${c.renewal_premium:,.2f} ({c.rate_change_pct:+.1f}%, "
                          f"{impact.price_shock_band}); churn {churn.churn_risk_score:.0f}/100 {tier} "
                          f"(retention {churn.retention_probability:.0%}"
                          + (f", book retention in this band {c.band_retention_rate:.0%} over {c.band_sample_size} renewals"
                             if c.band_retention_rate is not None else "") + f"). Drivers: {drivers}.")
        confidence = 0.9 - (0.05 if c.renewal_premium_estimated else 0) - (0.04 if c.band_sample_size < 20 else 0)
        if abs(churn.churn_risk_score - retention.HIGH_RISK_THRESHOLD) < 3 or abs(churn.churn_risk_score - retention.MEDIUM_RISK_THRESHOLD) < 3:
            confidence -= 0.04  # on a tier boundary

        def output(**kw) -> RenewalOutput:
            return RenewalOutput(policy_number=pol.policy_number, days_to_expiry=c.days_to_expiry,
                                 churn_risk_score=churn.churn_risk_score, retention_probability=churn.retention_probability,
                                 risk_tier=tier, high_risk_outreach_flag=tier == "HIGH",
                                 personalized_retention_offers=offers, premium_change_impact_summary=impact, **kw)

        if pol.status != "ACTIVE" or c.days_to_expiry < 0:
            out = output(automated_notice_status="NOT_DUE", agent_renewal_action_plan=[f"Policy is {pol.status}; no renewal action"])
            return AgentDecision(output=out, confidence=0.95, citations=citations, entity_type="policy", entity_id=pol.id,
                                 rationale=f"{pol.policy_number} is {pol.status} (expires {pol.expiration_date}); nothing to renew.")
        if plan.notice_status == "NOT_DUE":
            out = output(automated_notice_status="NOT_DUE", agent_renewal_action_plan=plan.steps)
            return AgentDecision(output=out, confidence=round(confidence, 2), citations=citations, entity_type="policy",
                                 entity_id=pol.id, rationale=base_rationale + " Outside the T-90 window: scored only.")

        review_log = ProposedAction(
            tool="log_crm_interaction", description=f"record the {window} renewal review on the CRM timeline",
            arguments={"idempotency_key": f"renewal-review:{pol.id}:{pol.expiration_date.isoformat()}:{window}",
                       "channel": "PORTAL", "direction": "OUTBOUND", "interaction_type": "RENEWAL_NOTICE",
                       "customer_id": c.customer_id, "policy_id": pol.id,
                       "subject": f"{window} renewal review: churn {churn.churn_risk_score:.0f} ({tier})",
                       "content": f"{impact.summary} Plan: {' | '.join(plan.steps)}"})

        if tier != "HIGH":
            auto_offers = [o for o in offers if o.offer_code != "DISCRETIONARY_CREDIT"]
            mode = "SEND" if plan.notice_status == "SENT" else "SCHEDULE"
            actions = [ProposedAction(tool="schedule_renewal_notice",
                                      description=f"{mode.lower()} the automated renewal notice ({len(auto_offers)} offer(s))",
                                      arguments={"policy_id": pol.id, "mode": mode, "window": window,
                                                 "offers": [o.model_dump(mode="json") for o in auto_offers]}),
                       review_log]
            out = output(automated_notice_status=plan.notice_status, agent_renewal_action_plan=plan.steps)
            return AgentDecision(output=out, rationale=base_rationale + f" {tier} risk: automated notice "
                                 f"{plan.notice_status.lower()}" + (f" with {len(auto_offers)} offer(s)." if auto_offers else "."),
                                 confidence=round(confidence, 2), citations=citations, actions=actions,
                                 interim_actions=[], entity_type="policy", entity_id=pol.id)

        # ---- HIGH risk: specialist (or supervisor) outreach via HITL
        spec = await ctx.call_tool("find_retention_specialist", state=pol.state)
        credit = next((o for o in offers if o.offer_code == "DISCRETIONARY_CREDIT"), None)
        needs_sup = bool(credit and credit.requires_supervisor_approval)

        def mock_points() -> TalkingPoints:
            pts = []
            if c.complaints_180d:
                pts.append(f"Acknowledge the recent experience ({c.complaints_180d[0]['subject']}) before discussing price.")
            pts.append(f"Explain the change: {impact.summary} Main drivers: {'; '.join(impact.drivers[:3]) or 'rate trend'}.")
            for o in offers[:3]:
                pts.append(f"Offer {o.offer_code.replace('_', ' ').lower()}: {o.description} (saves ${-o.premium_impact:,.0f})"
                           + (" - only once Supervisor approval is recorded" if o.requires_supervisor_approval else ""))
            return TalkingPoints(points=pts[:6])

        points = (await ctx.generate(LLMTask(
            name="renewal_save_talking_points", system=SYSTEM, output_model=TalkingPoints, mock=mock_points,
            prompt=(f"Policy {pol.policy_number} ({pol.line_of_business}), {c.days_to_expiry} days to renewal. "
                    f"{impact.summary} Drivers: {impact.drivers}. Churn drivers: {drivers}. Complaints: "
                    f"{[x['subject'] for x in c.complaints_180d]}. Offers: "
                    f"{[(o.offer_code, o.description, o.premium_impact) for o in offers]}")))).output.points
        who = f"{spec.name} ({spec.workload})" if spec.name else "the retention queue"
        steps = [f"Assigned to {who}"] + plan.steps + [f"Talking point: {p}" for p in points]
        product = get_product(pol.line_of_business).name
        best = [o for o in offers if o.offer_code != "DISCRETIONARY_CREDIT"][:2]
        if credit:
            best.append(credit)
        new_premium = round(c.renewal_premium * (1 - (credit.discount_pct if credit else 0)), 2)
        letter = (f"Hi {c.customer_name.split(' ')[0]}, thank you for {c.tenure_years:.0f} years with us. Your {product} "
                  f"policy {pol.policy_number} renews on {pol.expiration_date:%b %d, %Y}. We'd like to help with the "
                  f"renewal price: " + "; ".join(o.description for o in best) + "."
                  + (f" With the retention credit your renewal premium would be ${new_premium:,.2f}." if credit else "")
                  + " Your retention specialist will call you to go through the options.")
        actions: list[ProposedAction] = []
        if credit:
            actions.append(ProposedAction(tool="apply_retention_offer", description=credit.description,
                                          financial_impact=-credit.premium_impact,
                                          arguments={"policy_id": pol.id, "offer_code": "DISCRETIONARY_CREDIT",
                                                     "discount_pct": credit.discount_pct,
                                                     "reason": f"{window} save offer; churn {churn.churn_risk_score:.0f}"}))
        actions.append(ProposedAction(
            tool="send_notification", description="personal retention offer to the customer",
            arguments={"idempotency_key": f"retention-offer:{pol.id}:{pol.expiration_date.isoformat()}", "channel": "EMAIL",
                       "template": "RETENTION_OFFER", "recipient": c.email, "subject": f"Your renewal options - {pol.policy_number}",
                       "customer_id": c.customer_id, "policy_id": pol.id, "body": letter}))
        out = output(automated_notice_status="SUPPRESSED_FOR_AGENT_OUTREACH", agent_renewal_action_plan=steps)
        role = StaffRole.SUPERVISOR if needs_sup else StaffRole.RETENTION_SPECIALIST
        reason = (f"HIGH churn risk {churn.churn_risk_score:.0f}/100 at {window}: specialist outreach required (PC-CAT §5.4)"
                  + (f"; discretionary credit {credit.discount_pct:.1%} exceeds the 10% authority - Supervisor approval "
                     "(PC-CAT §5.2, GOV-AUTH §3)" if needs_sup else ""))
        if needs_sup:
            citations += [cite("PC-CAT §5.2"), cite("GOV-AUTH §3")]
        escalation = Escalation(reason=reason, task_type="RETENTION_DISCOUNT_APPROVAL" if needs_sup else "RETENTION_OUTREACH",
                                assigned_role=role, priority=Priority.URGENT if c.days_to_expiry <= 30 else Priority.HIGH,
                                financial_impact=-credit.premium_impact if credit else None)
        return AgentDecision(output=out, rationale=base_rationale + f" HIGH risk: notice suppressed; outreach task for "
                             f"{'a Supervisor' if needs_sup else 'a retention specialist'} ({who}).",
                             confidence=round(confidence, 2), citations=list(dict.fromkeys(citations)), actions=actions,
                             interim_actions=[review_log], escalation=escalation, entity_type="policy", entity_id=pol.id)

    async def on_escalated(self, ctx: RunContext, output: RenewalOutput, task, interim: list[dict[str, Any]]):
        due = task.sla_due_at
        plan = list(output.agent_renewal_action_plan)
        plan.insert(1, f"Outreach task {task.task_number} ({task.assigned_role}) due {due:%b %d %H:%M} UTC" if due
                    else f"Outreach task {task.task_number}")
        return output.model_copy(update={"outreach_task_id": task.id, "agent_renewal_action_plan": plan})

    async def on_executed(self, ctx: RunContext, output: RenewalOutput, executed: list[dict[str, Any]]):
        res = {e["tool"]: e["result"] for e in executed}
        notice = res.get("schedule_renewal_notice")
        applied = res.get("apply_retention_offer")
        upd: dict[str, Any] = {}
        if notice:
            upd["automated_notice_status"] = notice["status"]
        if applied:
            upd["agent_renewal_action_plan"] = list(output.agent_renewal_action_plan) + [
                f"Approved credit applied: renewal premium ${applied['renewal_premium_before']:,.2f} -> "
                f"${applied['renewal_premium_after']:,.2f}"]
        return output.model_copy(update=upd) if upd else output
