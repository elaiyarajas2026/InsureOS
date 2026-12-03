"""Agent 10 - Lead Qualification (SPEC §4.10).

Trigger: LEAD_CAPTURED. Screens the lead against UW-GEN baseline eligibility, scores conversion propensity,
tiers it (HOT/WARM/NURTURE/INELIGIBLE), picks the best licensed rep with capacity and writes a sales-ready
summary card. Actions: update the CRM lead (+ assignment), notify the rep, log the routing on the timeline.
"""
from __future__ import annotations

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, EventSpec, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.core.catalog import get_product
from app.knowledge.citations import cite
from app.schemas.agents import (
    EligibilityCheck,
    LeadQualificationInput,
    LeadQualificationOutput,
    LeadSummaryCard,
    RepAssignment,
)
from app.schemas.enums import AgentId, Channel, EventType, LeadStatus, LeadTier, StaffRole

SYSTEM = (
    "You are the Lead Qualification Agent of a P&C insurer. Write a concise, factual sales-ready summary card for "
    "the assigned rep. Use only the facts provided; never invent prices or promise coverage. Do not repeat contact "
    "details (email/phone) in the card."
)


@register_agent
class LeadQualificationAgent(BaseInsuranceAgent):
    agent_id = AgentId.LEAD_QUALIFICATION
    name = "Lead Qualification"
    description = "Scores, tiers and routes new leads (UW-GEN §2-§3)."
    input_model = LeadQualificationInput
    output_model = LeadQualificationOutput
    allowed_tools = frozenset({"get_lead", "check_baseline_eligibility", "score_lead_conversion_propensity",
                               "assign_optimal_sales_rep", "retrieve_guidelines", "update_lead_qualification",
                               "send_notification", "log_crm_interaction"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.SALES_REP
    default_entity_type = "lead"

    def entity_of(self, inp: LeadQualificationInput):
        return "lead", inp.lead_id

    async def analyze(self, ctx: RunContext, inp: LeadQualificationInput) -> AgentDecision:
        info = await ctx.call_tool("get_lead", lead_id=inp.lead_id)
        lead = info.lead
        elig = await ctx.call_tool("check_baseline_eligibility", lead_id=lead.id)
        score = await ctx.call_tool("score_lead_conversion_propensity", lead_id=lead.id)
        tier: LeadTier = score.tier
        citations = list(elig.citations) + [cite("UW-GEN §3.4"), cite("UW-GEN §3.5")]

        rep = None
        reasons: list[str] = []
        if tier in (LeadTier.HOT, LeadTier.WARM):
            reps = await ctx.call_tool("assign_optimal_sales_rep", state=lead.state, line_of_business=lead.product_interest)
            citations.append(reps.citation)
            if reps.candidates:
                rep = reps.candidates[0]
                routing, reasons = "ASSIGNED_TO_REP", rep.reasons
            else:
                routing = "AUTOMATED_NURTURE"
                reasons = [f"no licensed sales rep in {lead.state} has capacity; nurture until a rep is available"]
        elif tier is LeadTier.NURTURE:
            routing, reasons = "AUTOMATED_NURTURE", [f"score {score.score} below the WARM threshold (50)"]
        else:
            routing = "PARTNER_REFERRAL" if elig.partner_referral else "DISQUALIFIED"
            reasons = list(elig.failed_reasons)
        assignment = RepAssignment(staff_id=rep.staff_id if rep else None, name=rep.name if rep else None,
                                   routing=routing, reasons=reasons)

        product = get_product(lead.product_interest).name
        who = lead.business_name or f"{lead.first_name} {lead.last_name[:1]}."

        def mock_card() -> LeadSummaryCard:
            snapshot = f"{who} in {lead.state} ({lead.zip_code}), interested in {product}, via {lead.source}"
            if lead.current_carrier:
                snapshot += f"; currently with {lead.current_carrier}" + (
                    f" at ${lead.current_premium:,.0f}/yr" if lead.current_premium else "")
            points = [f"Confirm needs for {product} and the target effective date"]
            if lead.current_premium:
                points.append(f"Benchmark against the current ${lead.current_premium:,.0f} premium; lead with value, not price")
            if info.existing_customer:
                points.append(f"Existing customer ({', '.join(info.customer_active_lines)}): multi-policy discount (PC-CAT §3.1)")
            if lead.notes:
                points.append(f"Prospect note: {lead.notes}")
            risks = []
            if not lead.current_carrier:
                risks.append("Prior insurance not stated: confirm continuous coverage")
            if score.missing_data:
                risks.append(f"Missing data: {', '.join(score.missing_data)}")
            if tier is LeadTier.INELIGIBLE:
                risks = list(elig.failed_reasons)
            return LeadSummaryCard(
                headline=f"{tier.value} {product} lead - score {score.score:.0f}/100, "
                         f"{score.probability:.0%} conversion probability",
                prospect_snapshot=snapshot, intent_signals=score.signals or ["no engagement signals recorded"],
                product_fit=(f"{product} is available in {lead.state}" if elig.status == "ELIGIBLE"
                             else f"Not eligible: {'; '.join(elig.failed_reasons)}"),
                talking_points=points, risks_or_objections=risks or ["None identified"])

        card = (await ctx.generate(LLMTask(
            name="build_lead_summary_card", system=SYSTEM, output_model=LeadSummaryCard, mock=mock_card,
            prompt=(f"Lead {lead.lead_number}: {who}, state {lead.state}, product {product}, source {lead.source}, "
                    f"tier {tier.value}, score {score.score}, probability {score.probability}, signals {score.signals}, "
                    f"current carrier {lead.current_carrier}, current premium {lead.current_premium}, notes {lead.notes!r}, "
                    f"eligibility {elig.status} {elig.failed_reasons}, existing customer {info.existing_customer}.")))).output

        sla = score.follow_up_sla_minutes
        nba = {
            "ASSIGNED_TO_REP": f"{assignment.name} to call within {sla} minutes" if sla else "Rep outreach",
            "AUTOMATED_NURTURE": "Enroll in the automated nurture campaign; re-score on new engagement",
            "PARTNER_REFERRAL": "Refer to the partner program (state or line not written); do not quote",
            "DISQUALIFIED": "Close as ineligible; request a valid contact method or corrected details",
        }[routing]
        output = LeadQualificationOutput(
            lead_number=lead.lead_number, lead_qualification_score=score.score, conversion_probability=score.probability,
            lead_tier=tier, eligibility_check_status=EligibilityCheck(status=elig.status, checks=elig.checks,
                                                                     failed_reasons=elig.failed_reasons),
            recommended_sales_rep=assignment, sales_ready_lead_summary_card=card, next_best_action=nba,
            follow_up_sla_minutes=sla if routing == "ASSIGNED_TO_REP" else None)

        status = {"ASSIGNED_TO_REP": LeadStatus.ASSIGNED, "AUTOMATED_NURTURE": LeadStatus.NURTURE,
                  "PARTNER_REFERRAL": LeadStatus.INELIGIBLE, "DISQUALIFIED": LeadStatus.INELIGIBLE}[routing]
        actions = [ProposedAction(tool="update_lead_qualification", description=f"tier {tier.value}, status {status.value}",
                                  arguments={"lead_id": lead.id, "qualification_score": score.score,
                                             "conversion_probability": score.probability, "lead_tier": tier.value,
                                             "status": status.value, "assigned_rep_id": assignment.staff_id})]
        if rep is not None:
            actions.append(ProposedAction(
                tool="send_notification", description=f"notify {rep.name} of a {tier.value} lead",
                arguments={"idempotency_key": f"lead-assign:{lead.id}:{rep.staff_id}", "channel": Channel.EMAIL.value,
                           "template": "LEAD_ASSIGNED", "recipient": rep.email,
                           "subject": f"{tier.value} lead {lead.lead_number} - call within {sla} min",
                           "body": f"{card.headline}\n\n{card.prospect_snapshot}\n\nTalking points:\n- "
                                   + "\n- ".join(card.talking_points)}))
        actions.append(ProposedAction(
            tool="log_crm_interaction", description="record the qualification on the CRM timeline",
            arguments={"idempotency_key": f"lead-qualified:{lead.id}:{ctx.run.id}", "channel": Channel.PORTAL.value,
                       "direction": "INBOUND", "interaction_type": "INQUIRY", "lead_id": lead.id,
                       "customer_id": lead.customer_id, "subject": f"Lead qualified: {tier.value} ({score.score:.0f})",
                       "content": f"{nba}. Reasons: {'; '.join(reasons) or 'n/a'}"}))
        events = []
        if tier in (LeadTier.HOT, LeadTier.WARM):
            events.append(EventSpec(event_type=EventType.LEAD_QUALIFIED, entity_type="lead", entity_id=lead.id,
                                    payload={"lead_number": lead.lead_number, "tier": tier.value,
                                             "assigned_rep_id": assignment.staff_id}))

        # Confidence: rules are deterministic; thin data or a failed routing lowers it.
        confidence = 0.95 if tier is LeadTier.INELIGIBLE else 0.92
        confidence -= 0.04 * len([d for d in score.missing_data if d != "current_carrier"])
        if tier in (LeadTier.HOT, LeadTier.WARM) and rep is None:
            confidence = min(confidence, 0.7)  # a sales-ready lead without an owner needs a human
        if abs(score.score - 75) < 2 or abs(score.score - 50) < 2:
            confidence -= 0.05  # on a tier boundary
        rationale = (f"{lead.lead_number}: eligibility {elig.status}"
                     + (f" ({'; '.join(elig.failed_reasons)})" if elig.failed_reasons else "")
                     + f"; score {score.score} (intent {score.components['intent']:.0f}, fit {score.components['fit']:.0f}, "
                       f"source {score.components['source']:.0f}, timing {score.components['timing']:.0f}) -> {tier.value} "
                       f"per UW-GEN §3.4; routing {routing}" + (f" to {assignment.name}" if assignment.name else "") + ".")
        return AgentDecision(output=output, rationale=rationale, confidence=round(max(confidence, 0.0), 2),
                             citations=citations, actions=actions, events=events, entity_type="lead", entity_id=lead.id)
