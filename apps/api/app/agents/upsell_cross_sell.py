"""Agent 4 - Upsell & Cross-sell Advisor (SPEC §4.4).

Trigger: LIFE_EVENT_DETECTED (from Agent 5 or the CRM), or on demand. Reads the household (life events, in-force
lines and limits), finds protection gaps (PC-CAT §4.1-§4.3), matches products priced on the rating engine with an
indicative profile, builds bundles with multi-policy savings, scores conversion propensity and ranks the
opportunity in the producer's queue. Action: launch the personalised campaign - producer notified with the
pitch, customer messaged on their preferred channel, opportunity logged on the CRM timeline (idempotent, so a
re-detected life event never double-contacts the customer).
"""
from __future__ import annotations

import hashlib
from datetime import date
from typing import Any

from pydantic import BaseModel, Field

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.core.catalog import get_product
from app.knowledge.citations import cite
from app.schemas.agents import CrossSellInput, CrossSellOutput
from app.schemas.enums import AgentId, Priority, StaffRole

SYSTEM = (
    "You are the Upsell & Cross-sell Advisor of a P&C insurer, writing a call script for a licensed producer. Be "
    "consultative: open with the customer's news, explain each protection gap in plain language, then the "
    "recommended products and indicative prices exactly as given (say they are estimates pending a quote). No "
    "pressure tactics, no guarantees of coverage or price, no customer contact details."
)


class PitchDraft(BaseModel):
    script: str = Field(min_length=20, max_length=4000)
    customer_message: str = Field(min_length=10, max_length=1200)


@register_agent
class UpsellCrossSellAgent(BaseInsuranceAgent):
    agent_id = AgentId.UPSELL_CROSS_SELL
    name = "Upsell & Cross-sell Advisor"
    description = "Turns life events and coverage gaps into priced recommendations, bundles and a producer campaign."
    input_model = CrossSellInput
    output_model = CrossSellOutput
    allowed_tools = frozenset({"get_household_profile", "analyze_household_protection_gaps", "match_cross_sell_products",
                               "launch_cross_sell_campaign", "retrieve_guidelines"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.SALES_REP
    default_entity_type = "customer"

    def entity_of(self, inp: CrossSellInput):
        return "customer", inp.customer_id

    async def analyze(self, ctx: RunContext, inp: CrossSellInput) -> AgentDecision:
        events = [e.value for e in inp.life_events]
        prof = await ctx.call_tool("get_household_profile", customer_id=inp.customer_id, life_events=events)
        gaps = await ctx.call_tool("analyze_household_protection_gaps", customer_id=inp.customer_id, life_events=events)
        match = await ctx.call_tool("match_cross_sell_products", customer_id=inp.customer_id, life_events=events)
        first = prof.first_name or "there"
        recent = sorted(set(prof.recent_life_events) | set(events))
        news = ", ".join(e.replace("_", " ").lower() for e in recent) or "your coverage review"
        citations = list(gaps.citations) + [r.citation for r in match.recommendations if r.citation]

        if not match.recommendations:
            out = CrossSellOutput(
                coverage_gap_analysis=gaps.gaps, upsell_cross_sell_recommendations=[], personalized_product_bundles=[],
                outreach_priority_rank=match.outreach_priority_rank, outreach_priority=Priority.LOW,
                tailored_sales_pitch_script="No outreach recommended: in-force coverage already addresses the household's "
                                            "current life events and exposures.",
                conversion_propensity_score=match.conversion_propensity,
                campaign_trigger_notification={"triggered": False, "reason": "no protection gap found"})
            return AgentDecision(output=out, confidence=0.9, citations=citations or [cite("PC-CAT §4.1")],
                                 rationale=f"{prof.customer_number}: trigger {inp.trigger_event}, life events "
                                           f"{recent or 'none'}; lines {[x.line_of_business.value for x in prof.in_force]} "
                                           "- no gap requiring outreach.")

        recs = match.recommendations
        lines_txt = "\n".join(f"- {get_product(r.line_of_business).name}: ~${r.estimated_annual_premium:,.0f}/yr"
                              + (f", bundle savings ~${r.bundle_savings:,.0f}" if r.bundle_savings else "") + f" ({r.rationale})"
                              for r in recs)
        gaps_txt = "\n".join(f"- [{g.severity}] {g.gap}: {g.risk_explanation}" for g in gaps.gaps)

        def mock_pitch() -> PitchDraft:
            opener = (f"Hi {first}, this is your InsureOS advisor. Congratulations on {news} - I'm calling because big "
                      "changes like this often leave gaps in protection, and I'd like to make sure your family is covered.")
            body = " ".join(f"{g.gap}: {g.risk_explanation}" for g in gaps.gaps[:3])
            offer = "; ".join(f"{get_product(r.line_of_business).name} at about ${r.estimated_annual_premium:,.0f} a year"
                              for r in recs[:3])
            save = sum(r.bundle_savings for r in recs)
            bundle = match.bundles[0].bundle_name if match.bundles else None
            script = (f"OPEN: {opener}\nDISCOVER: Confirm the details we have ({', '.join(recent) or 'household'}) and "
                      f"ask about timing.\nGAPS: {body}\nRECOMMEND: {offer}."
                      + (f" Bundled ({bundle}) you'd save roughly ${save:,.0f} a year." if save else "")
                      + "\nCLOSE: These are estimates - with a few details I can prepare exact quotes today. "
                        "When is a good time?")
            msg = (f"Hi {first}, congratulations on {news}! Life changes like this are a good moment to review your "
                   f"protection. Based on your policies we see {len(gaps.gaps)} area(s) worth a look"
                   + (f" and estimated bundle savings of about ${save:,.0f}/year" if save else "")
                   + ". Your advisor will reach out shortly - or reply to choose a time.")
            return PitchDraft(script=script, customer_message=msg)

        pitch = (await ctx.generate(LLMTask(
            name="build_cross_sell_pitch", system=SYSTEM, output_model=PitchDraft, mock=mock_pitch,
            prompt=(f"Customer first name: {first}. Life events: {recent}. Trigger: {inp.trigger_event}. "
                    f"Context: {inp.context or 'n/a'}\nIn-force: {[x.line_of_business.value for x in prof.in_force]}\n"
                    f"Gaps:\n{gaps_txt}\nRecommendations:\n{lines_txt}\n"
                    f"Bundles: {[b.bundle_name for b in match.bundles]}")))).output

        products = [f"{r.line_of_business.value}{' (upsell)' if r.line_of_business in [x.line_of_business for x in prof.in_force] else ''}"
                    for r in recs]
        week = date.today().isocalendar()
        gaps_hash = hashlib.sha1("-".join(sorted(match.gap_codes)).encode()).hexdigest()[:10]
        key = f"xsell:{inp.customer_id}:{gaps_hash}:{week.year}W{week.week:02d}"
        headline = f"{match.outreach_priority.value} cross-sell: {news} - {', '.join(p.split(' ')[0] for p in products[:3])}"
        actions = [ProposedAction(
            tool="launch_cross_sell_campaign", description=f"producer + customer outreach ({match.outreach_priority.value})",
            arguments={"customer_id": inp.customer_id, "campaign_key": key, "trigger_event": inp.trigger_event,
                       "priority": match.outreach_priority.value, "propensity": match.conversion_propensity,
                       "products": products, "headline": headline[:200], "pitch_script": pitch.script,
                       "customer_message": pitch.customer_message})]
        out = CrossSellOutput(
            coverage_gap_analysis=gaps.gaps, upsell_cross_sell_recommendations=recs,
            personalized_product_bundles=match.bundles, outreach_priority_rank=match.outreach_priority_rank,
            outreach_priority=match.outreach_priority, tailored_sales_pitch_script=pitch.script,
            conversion_propensity_score=match.conversion_propensity,
            campaign_trigger_notification={"triggered": True, "campaign_key": key, "priority": match.outreach_priority.value,
                                           "products": products, "assumptions": match.assumptions})
        # Indicative pricing rests on assumptions (dwelling value, health class); thin profiles lower confidence.
        confidence = 0.9 if any(g.severity == "HIGH" for g in gaps.gaps) else 0.86
        if prof.annual_income is None:
            confidence -= 0.04
        if inp.trigger_event == "LIFE_EVENT" and not recent:
            confidence -= 0.1  # event payload without a recognisable life event
        rationale = (f"{prof.customer_number}: trigger {inp.trigger_event}; life events {recent or 'none'}; "
                     f"{len(gaps.gaps)} gap(s) ({', '.join(f'{g.gap} [{g.severity}]' for g in gaps.gaps)}); "
                     f"recommend {', '.join(products)}; propensity {match.conversion_propensity:.0%}, priority "
                     f"{match.outreach_priority.value}, queue rank {match.outreach_priority_rank} (PC-CAT §4).")
        return AgentDecision(output=out, rationale=rationale, confidence=round(confidence, 2),
                             citations=list(dict.fromkeys(citations)), actions=actions, entity_type="customer",
                             entity_id=inp.customer_id)

    async def on_executed(self, ctx: RunContext, output: CrossSellOutput, executed: list[dict[str, Any]]):
        res = next((e["result"] for e in executed if e["tool"] == "launch_cross_sell_campaign"), None)
        if not res:
            return output
        note = dict(output.campaign_trigger_notification) | {
            "campaign_id": res["campaign_id"], "producer_id": res["producer_id"], "producer_name": res["producer_name"],
            "customer_channel": res["customer_channel"], "customer_notification_status": res["customer_notification_status"],
            "producer_notified": res["producer_notified"], "follow_up_due": res["follow_up_due"],
            "duplicate": res["duplicate"]}
        return output.model_copy(update={"campaign_trigger_notification": note})
