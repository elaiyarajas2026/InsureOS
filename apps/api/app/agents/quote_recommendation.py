"""Agent 3 - Quote Recommendation (SPEC §4.3).

Trigger: RISK_APPROVED. Rates Basic / Recommended / Premier packages within the underwriter's approved terms
(minimum deductibles enforced, required endorsements attached), explains coverage gaps in plain language,
positions the price against competitor benchmarks, and prepares optimization tips and a talking script.
Action: issue the three PRESENTED quotes (premium of $50,000+ needs human approval, GOV-AUTH §2.3).
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, EventSpec, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.core import rules
from app.core.catalog import get_product
from app.knowledge.citations import cite
from app.models.base import new_id
from app.schemas.agents import (
    CompetitorComparison,
    CoverageGap,
    CoverageOption,
    QuotePackage,
    QuoteRecommendationInput,
    QuoteRecommendationOutput,
)
from app.schemas.enums import AgentId, EventType, LeadTier, LineOfBusiness, PackageTier, PaymentPlan, StaffRole, UWDecisionType

L = LineOfBusiness
LABELS = {PackageTier.BASIC: "Basic", PackageTier.RECOMMENDED: "Recommended", PackageTier.PREMIER: "Premier"}
BEST_FOR = {
    PackageTier.BASIC: "Budget-focused buyers with few assets who want required/entry limits at the lowest price",
    PackageTier.RECOMMENDED: "Most households: limits that match typical assets, standard deductibles, key add-ons",
    PackageTier.PREMIER: "Higher-asset households wanting high limits, low deductibles and full optional coverages",
}
SYSTEM = (
    "You are a quoting assistant for licensed insurance producers. Write a short, compliant talking script for "
    "presenting the quote packages: lead with needs and coverage, explain gaps plainly, state prices exactly as "
    "given, never guarantee claims outcomes, and close with a clear next step."
)


class TalkingScript(BaseModel):
    model_config = {"extra": "forbid"}
    agent_talking_script: str


def _coverage_reason(code: str, tier: PackageTier, lob: LineOfBusiness) -> str | None:
    reasons = {
        "GAP": "Covers the loan/lease balance above a totalled car's value",
        "NEWCAR": "Replaces a new car instead of paying depreciated value",
        "RENT": "Pays for a rental while your car is repaired",
        "ROAD": "Towing, jump-starts and lockouts",
        "WBU": "Sewer/drain backup is otherwise excluded",
        "ORD": "Pays building-code upgrades after a covered loss",
        "EQB": "Covers breakdown of home systems and appliances",
        "SVC": "Covers buried utility service lines",
        "IDT": "Identity theft recovery expenses",
    }
    return reasons.get(code)


@register_agent
class QuoteRecommendationAgent(BaseInsuranceAgent):
    agent_id = AgentId.QUOTE_RECOMMENDATION
    name = "Quote Recommendation"
    description = "Builds three personalised quote packages within the approved underwriting terms."
    input_model = QuoteRecommendationInput
    output_model = QuoteRecommendationOutput
    allowed_tools = frozenset({"get_submission", "get_uw_decision", "get_customer_profile", "query_pricing_engine",
                               "get_competitor_benchmarks", "detect_coverage_gaps", "retrieve_guidelines",
                               "issue_quote_package"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.UNDERWRITER
    max_auto_financial_impact = rules.HITL_HIGH_IMPACT_PREMIUM  # GOV-AUTH §2.3: annual premium >= $50,000
    default_entity_type = "submission"

    def entity_of(self, inp: QuoteRecommendationInput):
        return "submission", inp.submission_id

    async def analyze(self, ctx: RunContext, inp: QuoteRecommendationInput) -> AgentDecision:
        info = await ctx.call_tool("get_submission", submission_id=inp.submission_id)
        sub = info.submission
        dec = await ctx.call_tool("get_uw_decision", submission_id=sub.id, uw_decision_id=inp.uw_decision_id)
        if dec.submission_id != sub.id:
            raise ValueError(f"underwriting decision {dec.id} belongs to another submission")
        if dec.decision not in (UWDecisionType.APPROVE, UWDecisionType.APPROVE_WITH_CONDITIONS):
            raise ValueError(f"{sub.submission_number} is {dec.decision}; quotes require an approval (UW-GEN §6)")
        terms = dec.approved_terms or {}
        floors = terms.get("min_deductibles") or {}
        endorsements = list(terms.get("required_endorsements") or [])
        profile = await ctx.call_tool("get_customer_profile", customer_id=sub.customer_id)
        cust = profile.customer
        priced = await ctx.call_tool("query_pricing_engine", submission_id=sub.id, payment_plan=inp.payment_plan,
                                     min_deductibles=floors)
        by_tier = {p.package_tier: p for p in priced.packages}
        lob = sub.line_of_business
        product = get_product(lob)

        # --- recommended package
        risk = sub.risk_details
        financed = any(v.get("lienholder") for v in risk.get("vehicles", []))
        high_assets = (cust.annual_income or 0) >= 150_000 or float(risk.get("coverage_a_dwelling", 0)) >= 800_000
        if inp.requested_tier:
            rec_tier, why = inp.requested_tier, "requested by the producer"
        elif high_assets or (lob is L.PERSONAL_AUTO and financed and (cust.annual_income or 0) >= 100_000):
            rec_tier, why = PackageTier.PREMIER, "assets/financing justify high limits and gap protection"
        else:
            rec_tier, why = PackageTier.RECOMMENDED, "limits that match a typical household (PC-CAT §1.3)"
        rec = by_tier[rec_tier]

        # --- competitor position
        bench = (await ctx.call_tool("get_competitor_benchmarks", line_of_business=lob, state=sub.state,
                                     risk_tier=rec.risk_tier)).benchmarks
        if not bench:
            bench = (await ctx.call_tool("get_competitor_benchmarks", line_of_business=lob, state=sub.state)).benchmarks
        ours = rec.total_premium
        if bench:
            avg = round(sum(b.avg_annual_premium for b in bench) / len(bench), 2)
            low, high = min(b.low_premium for b in bench), max(b.high_premium for b in bench)
            position = "BELOW_MARKET" if ours < avg * 0.95 else "ABOVE_MARKET" if ours > avg * 1.05 else "AT_MARKET"
            pct = round(max(0.0, min(100.0, 100 * (ours - low) / max(high - low, 1))), 1)
            carriers = [b.carrier_name for b in bench]
            diff = (ours - avg) / avg
            summary = (f"Our {LABELS[rec_tier]} premium ${ours:,.2f} is {abs(diff):.0%} "
                       f"{'below' if diff < 0 else 'above'} the {len(bench)}-carrier average ${avg:,.2f} "
                       f"(range ${low:,.0f}-${high:,.0f}).")
        else:
            avg = low = high = ours
            position, pct, carriers = "AT_MARKET", 50.0, []
            summary = "No competitor benchmarks for this line/state; position not assessed."
            ctx.warnings.append("no competitor benchmarks available")
        comparison = CompetitorComparison(market_avg_premium=avg, market_low=low, market_high=high,
                                          our_recommended_premium=ours, position=position, percentile=pct,
                                          carriers_compared=carriers, summary=summary)

        # --- coverage gaps (for the recommended package)
        gaps = [CoverageGap(**g.model_dump()) for g in
                (await ctx.call_tool("detect_coverage_gaps", submission_id=sub.id, package_tier=rec_tier)).gaps]

        # --- packages
        quote_ids = {t: new_id() for t in PackageTier}

        def options(pb, tier) -> list[CoverageOption]:
            return [CoverageOption(code=c.code, name=c.name, limit=c.limit, deductible=c.deductible, premium=c.premium,
                                   recommended=tier == rec_tier, reason=_coverage_reason(c.code, tier, lob))
                    for c in pb.coverages]

        packages = [QuotePackage(package_tier=t, label=LABELS[t], quote_id=quote_ids[t], quote_number=None,
                                 coverages=options(by_tier[t], t), annual_premium=by_tier[t].total_premium,
                                 monthly_premium=round(by_tier[t].total_premium / 12, 2),
                                 discounts_applied=[d.code for d in by_tier[t].discounts], best_for=BEST_FOR[t])
                    for t in PackageTier]

        # --- optimization tips (PC-CAT §3 discounts not yet earned)
        applied = {d.code for d in rec.discounts}
        base = rec.base_premium
        tips: list[str] = []
        if inp.payment_plan is not PaymentPlan.ANNUAL:
            tips.append(f"Pay in full to save about ${base * rules.DISCOUNTS['PAID_IN_FULL']:,.0f}/yr (PC-CAT §3.2) and "
                        f"avoid installment fees")
            if "AUTOPAY" not in applied:
                tips.append(f"Enroll in autopay to save about ${base * rules.DISCOUNTS['AUTOPAY']:,.0f}/yr (PC-CAT §3.3)")
        if lob is L.PERSONAL_AUTO and "TELEMATICS" not in applied:
            tips.append(f"Join DriveSafe telematics for an 8% initial discount (~${base * 0.08:,.0f}/yr, PC-CAT §3.4)")
        if "MULTI_POLICY" not in applied and lob in rules.MULTI_POLICY_ELIGIBLE:
            partners = ", ".join(str(x).replace("_", " ").title() for x in product.bundle_partners)
            tips.append(f"Bundle with {partners} for the 12% multi-policy discount (~${base * 0.12:,.0f}/yr, PC-CAT §3.1)")
        if "PROTECTIVE_DEVICES" not in applied and lob in (L.PERSONAL_AUTO, L.HOMEOWNERS, L.RENTERS):
            tips.append("Install a monitored alarm / anti-theft device for a 4% protective-device discount (PC-CAT §3.7)")
        basic = by_tier[PackageTier.BASIC].total_premium
        if rec_tier is not PackageTier.BASIC:
            tips.append(f"Basic saves ${ours - basic:,.0f}/yr but raises deductibles and lowers limits - review the gap "
                        "analysis before downgrading")
        tips.append(f"Discounts are capped at {rules.MAX_TOTAL_DISCOUNT:.0%} combined (PC-CAT §3.9)")

        # --- conversion likelihood
        p = 0.35 + {LeadTier.HOT: 0.25, LeadTier.WARM: 0.12}.get(info.lead_tier, 0.0)
        p += {"BELOW_MARKET": 0.12, "AT_MARKET": 0.05, "ABOVE_MARKET": -0.08}[position]
        p += 0.08 if profile.active_policy_count else 0.0
        p -= 0.05 * sum(g.severity == "HIGH" for g in gaps)
        likelihood = round(max(0.05, min(0.95, p)), 3)

        name = cust.first_name or cust.business_name or "there"

        def mock_script() -> TalkingScript:
            gap_line = (" One thing I want to flag: " + gaps[0].plain_language_explanation + " " + gaps[0].recommended_fix
                        + ".") if gaps else ""
            return TalkingScript(agent_talking_script=(
                f"Hi {name}, thanks for the chance to quote your {product.name}. Based on what you told us, I'd recommend "
                f"our {LABELS[rec_tier]} package at ${ours:,.2f} a year (about ${ours / 12:,.2f} a month) because {why}. "
                f"It includes {', '.join(c.name for c in rec.coverages[:4])}.{gap_line} {summary} "
                f"If you'd like a lower price, Basic is ${basic:,.2f}; for maximum protection, Premier is "
                f"${by_tier[PackageTier.PREMIER].total_premium:,.2f}. "
                + (f"You could also save with: {tips[0].split(' (')[0].lower()}. " if tips else "")
                + "Shall we lock in the quote today? It's valid for 30 days."))

        script = (await ctx.generate(LLMTask(
            name="quote_talking_script", system=SYSTEM, output_model=TalkingScript, mock=mock_script,
            prompt=(f"Customer first name {name}; product {product.name}; packages "
                    f"{[(p.label, p.annual_premium) for p in packages]}; recommended {LABELS[rec_tier]} because {why}; "
                    f"gaps {[g.model_dump() for g in gaps]}; market: {summary}; tips {tips}.")))).output

        output = QuoteRecommendationOutput(
            recommended_coverage_options=options(rec, rec_tier), personalized_quote_packages=packages,
            recommended_package=rec_tier, plain_language_coverage_gap_analysis=gaps,
            competitive_pricing_comparison=comparison, premium_optimization_tips=tips,
            agent_talking_script=script.agent_talking_script, quote_conversion_likelihood_score=likelihood)

        effective = max(sub.requested_effective_date, date.today() + timedelta(days=1))
        specs: list[dict[str, Any]] = [
            {"id": quote_ids[t], "package_tier": t.value, "risk_tier": by_tier[t].risk_tier.value,
             "coverages": [c.model_dump() for c in by_tier[t].coverages],
             "premium_breakdown": by_tier[t].model_dump(mode="json"), "total_premium": by_tier[t].total_premium,
             "conversion_likelihood": likelihood if t == rec_tier else round(likelihood * 0.7, 3)}
            for t in PackageTier]
        top = max(p.total_premium for p in priced.packages)
        actions = [ProposedAction(
            tool="issue_quote_package", description=f"present 3 quotes ({LABELS[rec_tier]} recommended)",
            financial_impact=top,
            arguments={"submission_id": sub.id, "uw_decision_id": dec.id, "payment_plan": inp.payment_plan.value,
                       "effective_date": effective.isoformat(), "producer_id": info.lead_rep_id,
                       "endorsements": endorsements, "quotes": specs})]
        events = [EventSpec(event_type=EventType.QUOTE_GENERATED, entity_type="submission", entity_id=sub.id,
                            payload={"quote_ids": [quote_ids[t] for t in PackageTier],
                                     "recommended_quote_id": quote_ids[rec_tier], "recommended_tier": rec_tier.value,
                                     "submission_number": sub.submission_number})]

        citations = [cite("PC-CAT §1.3"), cite("PC-CAT §2.1"), cite("PC-CAT §3.9")]
        citations += [g.citation for g in gaps if g.citation]
        if floors:
            citations.append(cite("UW-GEN §6"))
        if endorsements and "HO-ROOF-ACV" in endorsements:
            citations.append(cite("PW-HO §3.2"))
        confidence = 0.9 - (0.06 if not bench else 0) - (0.04 if inp.requested_tier and inp.requested_tier != rec_tier else 0)
        rationale = (f"{sub.submission_number} approved ({dec.decision}); rated 3 packages on the {inp.payment_plan.value} "
                     f"plan within approved terms (min deductibles {floors or 'none'}, endorsements {endorsements or 'none'}). "
                     f"Recommend {LABELS[rec_tier]} at ${ours:,.2f} because {why}; market position {position} "
                     f"({pct:.0f}th percentile); {len(gaps)} coverage gap(s); conversion likelihood {likelihood:.0%}.")
        return AgentDecision(output=output, rationale=rationale, confidence=round(confidence, 2),
                             citations=list(dict.fromkeys(citations)), actions=actions, events=events,
                             entity_type="submission", entity_id=sub.id)

    async def on_executed(self, ctx: RunContext, output: QuoteRecommendationOutput, executed: list[dict[str, Any]]):
        issued = next((e["result"] for e in executed if e["tool"] == "issue_quote_package"), None)
        if not issued:
            return output
        numbers = {q["id"]: q["quote_number"] for q in issued["quotes"]}
        packages = [p.model_copy(update={"quote_number": numbers.get(p.quote_id)}) for p in output.personalized_quote_packages]
        return output.model_copy(update={"personalized_quote_packages": packages})
