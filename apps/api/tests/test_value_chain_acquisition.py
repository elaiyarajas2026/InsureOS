"""Phase 3: Agents 10, 9, 3 and 1 - rule engines, per-agent behaviour on the seeded demo scenarios, HITL
resumption, idempotency, and the end-to-end Lead -> UW -> Quote -> Bind -> Policy Setup orchestration.

Named to run after the seed-invariant tests, because it mutates the shared seeded database.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app import models as m
from app.agents.registry import get_agent
from app.agents.runtime import hitl
from app.agents.runtime.base import AgentDecision, AgentRunError
from app.agents.runtime.events import bus
from app.core import leads as lead_rules
from app.core import quoting, underwriting
from app.db import get_sessionmaker
from app.knowledge.citations import cite
from app.schemas.enums import (
    AgentId,
    AgentRunStatus,
    CreditTier,
    EventType,
    HITLStatus,
    LeadSource,
    LeadStatus,
    LeadTier,
    LineOfBusiness,
    PackageTier,
    PolicyStatus,
    QuoteStatus,
    StaffRole,
    SubmissionStatus,
    UWDecisionType,
)

API = "/api/v1"
L = LineOfBusiness


@pytest.fixture(autouse=True)
def inline_bus():
    bus.auto_orchestration, bus.mode = True, "inline"
    yield
    bus.auto_orchestration, bus.mode = True, "inline"


async def one(model, **where):
    async with get_sessionmaker()() as s:
        stmt = select(model)
        for k, v in where.items():
            stmt = stmt.where(getattr(model, k) == v)
        return (await s.execute(stmt)).scalar_one_or_none()


async def many(model, *conds, order=None):
    async with get_sessionmaker()() as s:
        stmt = select(model).where(*conds)
        if order is not None:
            stmt = stmt.order_by(order)
        return list((await s.execute(stmt)).scalars().all())


async def staff(role: StaffRole) -> m.StaffMember:
    return (await many(m.StaffMember, m.StaffMember.role == role, m.StaffMember.active.is_(True), order=m.StaffMember.id))[0]


# ====================================================================== pure rule engines
def _lead(**over) -> lead_rules.LeadSnapshot:
    base = dict(lead_number="LEAD-X", state="TX", product_interest=L.PERSONAL_AUTO, source=LeadSource.WEB_QUOTE_FUNNEL,
                email="a.b@example.com", phone="(512) 555-0100", date_of_birth=date(1990, 1, 1))
    return lead_rules.LeadSnapshot(**(base | over))


def test_lead_eligibility_rules_cite_uw_gen():
    ok = lead_rules.check_eligibility(_lead())
    assert ok.eligible and all(c.passed for c in ok.checks)
    nv = lead_rules.check_eligibility(_lead(state="NV"))
    assert not nv.eligible and nv.state_related and nv.failed[0].citation_ref == "UW-GEN §2.1"
    ca_home = lead_rules.check_eligibility(_lead(state="CA", product_interest=L.HOMEOWNERS))
    assert [c.citation_ref for c in ca_home.failed] == ["UW-GEN §2.2"]
    bad_contact = lead_rules.check_eligibility(_lead(email="not-an-email", phone="12345"))
    assert [c.citation_ref for c in bad_contact.failed] == ["UW-GEN §3.1"] and not bad_contact.state_related
    assert lead_rules.check_eligibility(_lead(email=None, phone="1-512-555-0100")).eligible  # 11 digits with country code
    minor = lead_rules.check_eligibility(_lead(date_of_birth=date.today() - timedelta(days=365 * 17)), today=date.today())
    assert [c.citation_ref for c in minor.failed] == ["UW-GEN §3.2"]
    excluded = lead_rules.check_eligibility(_lead(product_interest=L.BUSINESS_OWNERS, business_name="Green Leaf Cannabis Co"))
    assert [c.citation_ref for c in excluded.failed] == ["UW-GEN §3.3"]


def test_lead_scoring_tiers_and_probability():
    hot_signals = {"quote_started": True, "quote_completed": True, "return_visits_7d": 4, "time_on_site_sec": 900,
                   "pages_viewed": 12, "requested_callback": True}
    hot = _lead(digital_signals=hot_signals, current_carrier="Summit", current_premium=2000.0)
    sc = lead_rules.score_lead(hot, lead_rules.check_eligibility(hot))
    assert sc.tier is LeadTier.HOT and sc.score >= 75 and sc.follow_up_sla_minutes == 15
    cold = _lead(source=LeadSource.AGGREGATOR, digital_signals={"pages_viewed": 1})
    sc_cold = lead_rules.score_lead(cold, lead_rules.check_eligibility(cold))
    assert sc_cold.tier is LeadTier.NURTURE and sc_cold.follow_up_sla_minutes is None
    assert "current_carrier" in sc_cold.missing_data
    inel = _lead(state="NV")
    sc_inel = lead_rules.score_lead(inel, lead_rules.check_eligibility(inel))
    assert sc_inel.tier is LeadTier.INELIGIBLE and sc_inel.probability == 0
    probs = [lead_rules.conversion_probability(x) for x in (20, 50, 62, 75, 95)]
    assert probs == sorted(probs) and abs(probs[2] - 0.475) < 0.01
    assert lead_rules.tier_for(74.9) is LeadTier.WARM and lead_rules.tier_for(49.9) is LeadTier.NURTURE


HOME = {"lob": "HOMEOWNERS", "property_address": "1 Main St, Atlanta, GA 30301", "year_built": 2005, "construction": "FRAME",
        "square_feet": 2200, "roof_type": "ASPHALT_SHINGLE", "roof_age_years": 8, "protection_class": 4,
        "coverage_a_dwelling": 420000, "distance_to_coast_miles": 200, "flood_zone": "X", "wildfire_score": 12}
AUTO = {"lob": "PERSONAL_AUTO", "garaging_zip": "78701",
        "drivers": [{"name": "Pat Doe", "age": 36, "years_licensed": 19}],
        "vehicles": [{"vin": "1HGCM82633A004352", "year": 2022, "make": "Honda", "model": "Accord", "value": 26000,
                      "annual_mileage": 11000}]}


def uw(lob, risk, state="GA", **kw) -> underwriting.UWEvaluation:
    return underwriting.evaluate(underwriting.UWInputs(lob=lob, state=state, risk_details=risk, as_of=date(2026, 12, 3), **kw))


def test_underwriting_engine_homeowners_rules():
    clean = uw(L.HOMEOWNERS, HOME)
    assert clean.recommendation is UWDecisionType.APPROVE and clean.appetite_fit == "IN_APPETITE"
    assert clean.min_deductibles == {"COV_A": 1000.0} and not clean.adverse
    refer = uw(L.HOMEOWNERS, HOME | {"wildfire_score": 65})
    assert refer.recommendation is UWDecisionType.REFER and refer.adverse[0].ref == "UW-HO §4.1"
    decline = uw(L.HOMEOWNERS, HOME | {"wildfire_score": 86, "roof_type": "WOOD_SHAKE"}, state="CO")
    assert decline.recommendation is UWDecisionType.DECLINE
    assert {f.ref for f in decline.adverse} == {"UW-HO §3.1", "UW-HO §4.1"} and decline.risk_score > 70
    acv = uw(L.HOMEOWNERS, HOME | {"roof_age_years": 18, "flood_zone": "AE"})
    assert acv.recommendation is UWDecisionType.APPROVE_WITH_CONDITIONS
    assert acv.required_endorsements == ["HO-ROOF-ACV"]
    assert "Signed flood exclusion acknowledgement" in acv.conditions
    old_roof = uw(L.HOMEOWNERS, HOME | {"roof_age_years": 27})
    assert old_roof.recommendation is UWDecisionType.DECLINE
    water = uw(L.HOMEOWNERS, HOME, loss_history=[{"date": "2025-03-01", "cause": "WATER_DAMAGE"},
                                                 {"date": "2024-03-01", "cause": "WATER_DAMAGE"}])
    assert water.recommendation is UWDecisionType.DECLINE and water.adverse[0].ref == "UW-HO §5.1"
    ca = uw(L.HOMEOWNERS, HOME, state="CA")  # HO moratorium (UW-GEN §2.2)
    assert ca.recommendation is UWDecisionType.DECLINE and ca.adverse[0].ref == "UW-GEN §2.2"
    hazard_override = uw(L.HOMEOWNERS, HOME, external={"wildfire_score": 81})
    assert hazard_override.recommendation is UWDecisionType.DECLINE


def test_underwriting_engine_auto_and_commercial_rules():
    assert uw(L.PERSONAL_AUTO, AUTO, state="TX").recommendation is UWDecisionType.APPROVE
    dui = AUTO | {"drivers": [AUTO["drivers"][0] | {"dui_5y": True}]}
    assert uw(L.PERSONAL_AUTO, dui, state="TX").recommendation is UWDecisionType.DECLINE
    refer = AUTO | {"drivers": [AUTO["drivers"][0] | {"violations_3y": 4}], "prior_insurance_lapse_days": 45}
    ev = uw(L.PERSONAL_AUTO, refer, state="PA")
    assert ev.recommendation is UWDecisionType.REFER and {f.ref for f in ev.adverse} == {"UW-PA §3.2", "UW-PA §3.4"}
    three = AUTO | {"drivers": [AUTO["drivers"][0] | {"at_fault_accidents_3y": 3}]}
    assert uw(L.PERSONAL_AUTO, three, state="TX").recommendation is UWDecisionType.DECLINE
    rideshare = AUTO | {"vehicles": [AUTO["vehicles"][0] | {"usage": "RIDESHARE"}]}
    assert uw(L.PERSONAL_AUTO, rideshare, state="TX").required_endorsements == ["PA-RIDESHARE-GAP"]
    assert uw(L.PERSONAL_AUTO, AUTO, state="NV").recommendation is UWDecisionType.DECLINE
    bop = {"lob": "BUSINESS_OWNERS", "business_name": "X", "business_class": "CANNABIS", "naics_code": "453998",
           "annual_revenue": 900000, "employees": 8, "years_in_business": 4, "property_address": "a", "building_value": 0,
           "business_personal_property": 150000, "construction": "JOISTED_MASONRY", "year_built": 1999, "protection_class": 4}
    canna = uw(L.BUSINESS_OWNERS, bop, state="CO")
    assert canna.recommendation is UWDecisionType.DECLINE and canna.adverse[0].ref == "UW-CL §2.3"
    assert uw(L.BUSINESS_OWNERS, bop | {"business_class": "RESTAURANT"}, state="CO").recommendation is UWDecisionType.REFER
    assert uw(L.BUSINESS_OWNERS, bop | {"business_class": "OFFICE"}, state="CO").recommendation is UWDecisionType.APPROVE
    cyber = {"lob": "CYBER", "insured_type": "SMALL_BUSINESS", "annual_revenue": 2e6, "employees": 20, "records_held": 5000}
    assert uw(L.CYBER, cyber, state="TX").recommendation is UWDecisionType.APPROVE_WITH_CONDITIONS
    assert uw(L.CYBER, cyber | {"annual_revenue": 8e6}, state="TX").recommendation is UWDecisionType.REFER
    # credit tier moves the risk score, never the decision (UW-PA §5)
    poor = uw(L.PERSONAL_AUTO, AUTO, state="TX", credit_tier=CreditTier.POOR)
    assert poor.recommendation is UWDecisionType.APPROVE and poor.risk_score > uw(L.PERSONAL_AUTO, AUTO, state="TX").risk_score


def test_every_engine_reference_resolves_to_a_kb_citation():
    assert cite("UW-HO §4.1") == "UW-HO §4.1 Wildfire"
    with pytest.raises(KeyError):
        cite("UW-HO §9.9")
    import inspect
    import re

    src = inspect.getsource(underwriting) + inspect.getsource(lead_rules)
    for ref in set(re.findall(r'"((?:UW|PW|PC|SV|GOV)-[A-Z]+ §[\d.]+)"', src)):
        assert cite(ref)


def test_quoting_helpers():
    floors = quoting.enforce_min_deductibles(L.PERSONAL_AUTO, PackageTier.PREMIER, {"COLL": 500.0, "COMP": 500.0})
    assert floors == {"COMP": 500.0}  # premier COMP default 250 lifted to the floor; COLL default already 500
    assert quoting.enforce_min_deductibles(L.PERSONAL_AUTO, PackageTier.BASIC, {"COLL": 500.0}) == {}
    assert quoting.within_tolerance(104.9, 100) and not quoting.within_tolerance(105.1, 100)
    assert not quoting.within_tolerance(1, 0)


# ====================================================================== Agent 10 - lead qualification
async def test_agent10_hot_lead_is_assigned_to_a_licensed_rep(manifest, seeded):
    lead = await one(m.Lead, lead_number=manifest["HOT_LEAD"]["lead_number"])
    res = await get_agent(AgentId.LEAD_QUALIFICATION).run({"lead_id": lead.id})
    out = res.output
    assert out.lead_tier is LeadTier.HOT and out.lead_qualification_score >= 75
    assert out.eligibility_check_status.status == "ELIGIBLE" and out.follow_up_sla_minutes == 15
    assert out.recommended_sales_rep.routing == "ASSIGNED_TO_REP"
    assert not res.requires_human_approval and res.confidence_score >= 0.8
    assert "UW-GEN §3.4 Lead Tiering" in res.citations and "UW-GEN §3.6 Rep Assignment" in res.citations
    assert {t.tool_name for t in res.tools_called} >= {"get_lead", "check_baseline_eligibility",
                                                         "score_lead_conversion_propensity", "assign_optimal_sales_rep"}
    rep = await one(m.StaffMember, id=out.recommended_sales_rep.staff_id)
    assert "TX" in rep.licensed_states and rep.role is StaffRole.SALES_REP
    row = await one(m.Lead, id=lead.id)
    assert row.status is LeadStatus.ASSIGNED and row.assigned_rep_id == rep.id and row.lead_tier is LeadTier.HOT
    note = await one(m.Notification, idempotency_key=f"lead-assign:{lead.id}:{rep.id}")
    assert note.recipient == rep.email and "HOT" in note.subject
    ev = await one(m.PlatformEvent, event_type=EventType.LEAD_QUALIFIED, entity_id=lead.id)
    assert ev.trace_id == res.trace_id and ev.payload["assigned_rep_id"] == rep.id
    # the summary card never carries contact PII
    card = out.sales_ready_lead_summary_card.model_dump_json()
    assert lead.email not in card and lead.phone not in card


async def test_agent10_ineligible_and_invalid_contact(manifest):
    agent = get_agent(AgentId.LEAD_QUALIFICATION)
    nv = await one(m.Lead, lead_number=manifest["INELIGIBLE_LEAD"]["lead_number"])
    res = await agent.run({"lead_id": nv.id})
    assert res.output.lead_tier is LeadTier.INELIGIBLE
    assert res.output.recommended_sales_rep.routing == "PARTNER_REFERRAL"
    assert any("UW-GEN §2.1" in r for r in res.output.eligibility_check_status.failed_reasons)
    assert (await one(m.Lead, id=nv.id)).status is LeadStatus.INELIGIBLE
    bad = await one(m.Lead, lead_number=manifest["INVALID_CONTACT_LEAD"]["lead_number"])
    res = await agent.run({"lead_id": bad.id})
    assert res.output.recommended_sales_rep.routing == "DISQUALIFIED" and res.output.follow_up_sla_minutes is None
    assert any("UW-GEN §3.1" in r for r in res.output.eligibility_check_status.failed_reasons)
    assert await one(m.PlatformEvent, event_type=EventType.LEAD_QUALIFIED, entity_id=bad.id) is None


async def test_agent10_rerun_is_idempotent(manifest):
    lead = await one(m.Lead, lead_number=manifest["HOT_LEAD"]["lead_number"])
    agent = get_agent(AgentId.LEAD_QUALIFICATION)
    rep_before = await one(m.StaffMember, id=lead.assigned_rep_id)
    first = await agent.run({"lead_id": lead.id}, idempotency_key="phase3-lead-idem")
    second = await agent.run({"lead_id": lead.id}, idempotency_key="phase3-lead-idem")
    assert first.run_id == second.run_id
    rep_after = await one(m.StaffMember, id=lead.assigned_rep_id)
    assert rep_after.current_workload == rep_before.current_workload  # same rep re-chosen: no double count


# ====================================================================== Agent 9 - underwriting assist (+ chain to Agent 3)
async def test_agent9_clean_home_approves_and_chains_to_quotes(manifest):
    sub = await one(m.Submission, submission_number=manifest["CLEAN_HOME_SUBMISSION"]["submission_number"])
    res = await get_agent(AgentId.UNDERWRITING_ASSIST).run({"submission_id": sub.id})
    out = res.output
    assert out.underwriting_recommendation in (UWDecisionType.APPROVE, UWDecisionType.APPROVE_WITH_CONDITIONS)
    assert not res.requires_human_approval and out.uw_decision_id
    assert out.sla_status_and_aging_alert.status in ("ON_TRACK", "AT_RISK", "BREACHED")
    assert out.submission_priority_rank >= 1 and out.letter_draft is None
    assert all(c.citation in res.citations or c.citation.startswith("GOV") for c in out.cited_guidelines_and_appetite_rules)
    dec = await one(m.UnderwritingDecision, id=out.uw_decision_id)
    terms = dec.approved_terms
    assert dec.is_final and dec.decided_by == AgentId.UNDERWRITING_ASSIST.value
    assert set(terms["rated_premiums"]) == {"BASIC", "RECOMMENDED", "PREMIER"}
    assert set(terms["rated_premiums_by_plan"]) == {"ANNUAL", "SEMI_ANNUAL", "QUARTERLY", "MONTHLY"}
    assert terms["min_deductibles"] == {"COV_A": 1000.0}
    ev = await one(m.PlatformEvent, event_type=EventType.RISK_APPROVED, entity_id=sub.id)
    assert ev.payload["uw_decision_id"] == dec.id and ev.status == "PROCESSED"
    assert ev.dispatch_log[0]["agent_id"] == AgentId.QUOTE_RECOMMENDATION.value
    # Agent 3 ran inline off RISK_APPROVED in the same trace
    quotes = await many(m.Quote, m.Quote.submission_id == sub.id, order=m.Quote.total_premium)
    assert [q.package_tier for q in quotes] == [PackageTier.BASIC, PackageTier.RECOMMENDED, PackageTier.PREMIER]
    assert all(q.status is QuoteStatus.PRESENTED and q.uw_decision_id == dec.id for q in quotes)
    for q in quotes:  # quoted premium == the premium UW approved (same rating context)
        assert q.total_premium == pytest.approx(terms["rated_premiums"][q.package_tier.value])
    assert (await one(m.Submission, id=sub.id)).status is SubmissionStatus.QUOTED
    a3 = await one(m.AgentRun, agent_id=AgentId.QUOTE_RECOMMENDATION.value, entity_id=sub.id)
    assert a3.trace_id == res.trace_id and a3.parent_run_id == res.run_id
    q_out = a3.output_payload["output"]
    assert len(q_out["personalized_quote_packages"]) == 3
    assert {p["quote_number"] for p in q_out["personalized_quote_packages"]} == {q.quote_number for q in quotes}
    assert q_out["competitive_pricing_comparison"]["carriers_compared"]
    assert q_out["agent_talking_script"] and 0 < q_out["quote_conversion_likelihood_score"] < 1


async def test_agent9_wildfire_decline_requires_underwriter_signoff(manifest):
    sub = await one(m.Submission, submission_number=manifest["WILDFIRE_DECLINE_SUBMISSION"]["submission_number"])
    res = await get_agent(AgentId.UNDERWRITING_ASSIST).run({"submission_id": sub.id})
    out = res.output
    assert out.underwriting_recommendation is UWDecisionType.DECLINE and out.appetite_fit == "OUT_OF_APPETITE"
    assert res.requires_human_approval and "GOV-AUTH §2.2" in res.escalation_reason
    assert "UW-HO §4.1 Wildfire" in res.citations and "GOV-AUTH §2.2 Adverse Underwriting Actions" in res.citations
    assert "unable to offer coverage" in out.letter_draft and "UW-HO §4.1" in out.letter_draft
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.task_type == "UW_DECLINE_SIGNOFF" and task.assigned_role is StaffRole.UNDERWRITER
    assert task.priority in ("HIGH", "URGENT")
    # interim routing happened, the decision and the letter did not (GOV-AUTH §2.2)
    row = await one(m.Submission, id=sub.id)
    assert row.status is SubmissionStatus.IN_REVIEW and row.assigned_underwriter_id
    assert await one(m.UnderwritingDecision, id=out.uw_decision_id) is None
    assert await one(m.Notification, idempotency_key=f"uw-letter:{out.uw_decision_id}") is None

    underwriter = await one(m.StaffMember, id=row.assigned_underwriter_id)
    resolved = await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=underwriter.id,
                                  feedback="Agree: wildfire 86 and wood shake roof.")
    assert resolved.resume_run_id
    dec = await one(m.UnderwritingDecision, id=out.uw_decision_id)
    assert dec.decision is UWDecisionType.DECLINE and dec.letter_draft
    assert (await one(m.Submission, id=sub.id)).status is SubmissionStatus.DECLINED
    letter = await one(m.Notification, idempotency_key=f"uw-letter:{dec.id}")
    assert letter.template == "UW_DECLINE"
    resumed = await one(m.AgentRun, id=resolved.resume_run_id)
    assert resumed.output_payload["output"]["underwriting_recommendation"] == "DECLINE"
    assert (await one(m.AgentRun, id=res.run_id)).status is AgentRunStatus.COMPLETED
    # a declined submission cannot be quoted
    with pytest.raises(AgentRunError, match="quotes require an approval"):
        await get_agent(AgentId.QUOTE_RECOMMENDATION).run({"submission_id": sub.id})


async def test_agent9_refer_and_out_of_appetite_commercial(manifest):
    agent = get_agent(AgentId.UNDERWRITING_ASSIST)
    sub = await one(m.Submission, submission_number=manifest["REFER_AUTO_SUBMISSION"]["submission_number"])
    res = await agent.run({"submission_id": sub.id})
    assert res.output.underwriting_recommendation is UWDecisionType.REFER
    assert {"UW-PA §3.2 Moving Violations", "UW-PA §3.4 Prior Insurance Lapse"} <= set(res.citations)
    assert "please provide" in res.output.letter_draft
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.task_type == "UW_REFERRAL" and task.proposed_action["actions"][0]["tool"] == "record_uw_decision"
    canna = await one(m.Submission, submission_number=manifest["CANNABIS_BOP_SUBMISSION"]["submission_number"])
    res = await agent.run({"submission_id": canna.id})
    assert res.output.underwriting_recommendation is UWDecisionType.DECLINE
    assert "UW-CL §2.3 Out of Appetite" in res.citations and res.requires_human_approval


async def test_agent9_hazard_override_and_quote_agent_authority(seeded, monkeypatch):
    """A fresh clean auto submission: hazard overrides flow into the engine; a premium above the quote agent's
    authority is escalated and the approved proposal then creates the quotes (GOV-AUTH §2.3)."""
    cust = (await many(m.Customer, m.Customer.state == "TX", m.Customer.customer_type == "INDIVIDUAL",
                       order=m.Customer.customer_number))[0]
    async with get_sessionmaker()() as s:
        from app.core.numbering import next_number
        from app.core.sla import submission_sla_due
        from app.models.base import new_id, utcnow

        now = utcnow()
        sub = m.Submission(id=new_id(), submission_number=await next_number(s, "submission", on=now.date()),
                           customer_id=cust.id, line_of_business=L.PERSONAL_AUTO, channel="DIRECT", state="TX",
                           risk_details=AUTO, requested_coverages=[], loss_history=[], external_risk_data={"mvr_points": 0},
                           requested_effective_date=date.today() + timedelta(days=10), status=SubmissionStatus.RECEIVED,
                           priority="NORMAL", received_at=now, sla_due_at=submission_sla_due(now, L.PERSONAL_AUTO))
        s.add(sub)
        await s.commit()
    quote_agent = get_agent(AgentId.QUOTE_RECOMMENDATION)
    monkeypatch.setattr(type(quote_agent), "max_auto_financial_impact", 100.0)
    res = await get_agent(AgentId.UNDERWRITING_ASSIST).run({"submission_id": sub.id})
    assert res.output.underwriting_recommendation is UWDecisionType.APPROVE
    run3 = await one(m.AgentRun, agent_id=AgentId.QUOTE_RECOMMENDATION.value, entity_id=sub.id)
    assert run3.status is AgentRunStatus.PENDING_APPROVAL
    task = await one(m.HITLTask, run_id=run3.id)
    assert task.task_type == "HIGH_FINANCIAL_IMPACT" and task.financial_impact > 100
    assert await many(m.Quote, m.Quote.submission_id == sub.id) == []
    reviewer = await staff(StaffRole.UNDERWRITER)
    resolved = await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=reviewer.id)
    quotes = await many(m.Quote, m.Quote.submission_id == sub.id)
    assert len(quotes) == 3
    packages = (await one(m.AgentRun, id=resolved.resume_run_id)).output_payload["output"]["personalized_quote_packages"]
    assert all(p["quote_number"] for p in packages)  # numbers filled in after the approved execution

    # hazard overrides are applied by the engine (UW-HO §4.1 via the feed, not the application)
    from app.agents.runtime.tools import ToolContext, registry as tools

    async with get_sessionmaker()() as s:
        clean_home = (await s.execute(select(m.Submission).where(m.Submission.line_of_business == L.HOMEOWNERS,
                                                                 m.Submission.status == SubmissionStatus.RECEIVED))).scalars().first()
        ctx = ToolContext(s, "t", "test")
        ev = await tools.call(ctx, "evaluate_risk_and_appetite",
                              {"submission_id": clean_home.id, "external_hazard_overrides": {"wildfire_score": 91}})
        assert ev.recommendation is UWDecisionType.DECLINE and ev.external_data_used["wildfire_score"] == 91


# ====================================================================== Agent 1 - policy setup
async def test_agent1_issues_policy_for_matching_bound_quote(manifest):
    q = await one(m.Quote, quote_number=manifest["BOUND_QUOTE_READY"]["quote_number"])
    agent = get_agent(AgentId.POLICY_SETUP)
    res = await agent.run({"quote_id": q.id})
    out = res.output
    assert out.validation_status == "PASSED" and out.issuance_lifecycle_status == "ISSUED"
    assert out.policy_number.startswith("PA-TX-") and out.billing_setup_status == "CREATED"
    assert out.welcome_notification_status == "SENT" and not res.requires_human_approval
    assert {d.document_type for d in out.documents_generated} >= {"DECLARATIONS", "POLICY_JACKET", "ID_CARD", "WELCOME_LETTER"}
    pol = await one(m.Policy, quote_id=q.id)
    assert pol.status is PolicyStatus.ACTIVE and pol.policy_number == out.policy_number
    assert pol.total_premium == q.total_premium and pol.coverages == q.coverages and pol.documents
    acct = await one(m.BillingAccount, policy_id=pol.id)
    assert acct.account_number == out.billing_account_number and acct.balance_due == 0
    inst = await many(m.BillingInstallment, m.BillingInstallment.billing_account_id == acct.id,
                      order=m.BillingInstallment.installment_number)
    assert len(inst) == 12 and inst[0].status == "PAID" and all(i.status == "SCHEDULED" for i in inst[1:])
    assert sum(i.amount for i in inst) == pytest.approx(pol.total_premium)
    welcome = await many(m.Notification, m.Notification.policy_id == pol.id, m.Notification.template == "WELCOME")
    assert {n.channel for n in welcome} == {"EMAIL", "SMS"}
    cust = await one(m.Customer, id=pol.customer_id)
    assert "NEW_BUSINESS" in cust.tags and "PROSPECT" not in cust.tags
    ev = await one(m.PlatformEvent, event_type=EventType.POLICY_ISSUED, entity_id=pol.id)
    assert ev.trace_id == res.trace_id

    again = await agent.run({"quote_id": q.id})  # re-delivery: no duplicates
    assert again.output.issuance_lifecycle_status == "ALREADY_ISSUED"
    assert again.output.policy_number == out.policy_number and again.output.billing_setup_status == "ALREADY_EXISTS"
    assert len(await many(m.Policy, m.Policy.quote_id == q.id)) == 1
    assert len(await many(m.Notification, m.Notification.policy_id == pol.id, m.Notification.template == "WELCOME")) == 2


async def test_agent1_mismatch_escalates_then_issues_after_review(manifest):
    q = await one(m.Quote, quote_number=manifest["BOUND_QUOTE_MISMATCH"]["quote_number"])
    res = await get_agent(AgentId.POLICY_SETUP).run({"quote_id": q.id})
    out = res.output
    assert out.validation_status == "MISMATCH_ESCALATED" and out.issuance_lifecycle_status == "PENDING_UW_REVIEW"
    mm = {x.field: x for x in out.mismatches}
    assert mm["coverages.COLL.deductible"].bound_value == 250 and mm["coverages.COLL.deductible"].approved_value == 500
    assert mm["coverages.COLL.deductible"].guideline_citation == "PW-PA §5.1 Collision"
    assert res.requires_human_approval and out.policy_id is None
    assert await one(m.Policy, quote_id=q.id) is None
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.task_type == "BOUND_TERMS_MISMATCH" and task.assigned_role is StaffRole.UW_OPS
    # a sales rep may not resolve a UW_OPS task
    with pytest.raises(hitl.HITLForbidden):
        await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=(await staff(StaffRole.SALES_REP)).id)
    ops = await staff(StaffRole.UW_OPS)
    resolved = await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=ops.id,
                                  feedback="Customer signed the deductible acknowledgement.")
    pol = await one(m.Policy, quote_id=q.id)
    assert pol is not None and pol.status is PolicyStatus.ACTIVE
    final = (await one(m.AgentRun, id=resolved.resume_run_id)).output_payload["output"]
    assert final["policy_number"] == pol.policy_number and final["issuance_lifecycle_status"] == "ISSUED"
    assert final["validation_status"] == "MISMATCH_ESCALATED" and final["billing_setup_status"] == "CREATED"


async def test_agent1_rejects_unbound_quote_terms(manifest):
    """A quote that is not BOUND fails validation and is held for review rather than issued."""
    presented = (await many(m.Quote, m.Quote.status == QuoteStatus.PRESENTED, order=m.Quote.quote_number))[0]
    res = await get_agent(AgentId.POLICY_SETUP).run({"quote_id": presented.id, "payment_plan": "ANNUAL"})
    fields = {x.field for x in res.output.mismatches}
    assert "quote.status" in fields and res.requires_human_approval
    if presented.payment_plan != "ANNUAL":
        assert "payment_plan" in fields


# ====================================================================== interim-action safety
async def test_interim_actions_must_be_safe_before_approval(manifest):
    from app.agents.runtime.base import ProposedAction, _interim

    class Ctx:  # minimal stand-in: _interim checks the registry before any call
        async def call_tool(self, *a, **k):  # pragma: no cover - must not be reached
            raise AssertionError("should not run")

    d = AgentDecision.model_construct(interim_actions=[ProposedAction(tool="issue_policy", arguments={})])
    with pytest.raises(PermissionError, match="not safe before approval"):
        await _interim(Ctx(), d)


# ====================================================================== end-to-end orchestration
async def test_e2e_lead_to_policy_single_trace(client):
    """POST lead -> Agent 10; POST submission -> Agent 9 -> RISK_APPROVED -> Agent 3 -> quotes;
    POST bind -> QUOTE_BOUND -> Agent 1 -> policy. One trace, one audit chain."""
    r = await client.post(f"{API}/leads", json={
        "first_name": "Morgan", "last_name": "Ellis", "email": "morgan.ellis@example.com", "phone": "512-555-0142",
        "date_of_birth": "1988-04-12", "state": "TX", "zip_code": "78701", "product_interest": "PERSONAL_AUTO",
        "source": "REFERRAL", "current_carrier": "Summit General", "current_premium": 1850,
        "digital_signals": {"quote_started": True, "quote_completed": True, "return_visits_7d": 3,
                            "time_on_site_sec": 840, "pages_viewed": 11, "requested_callback": True}})
    assert r.status_code == 201, r.text
    lead = r.json()
    assert lead["lead_tier"] == "HOT" and lead["status"] == "ASSIGNED" and lead["assigned_rep_id"]  # Agent 10 ran inline

    r = await client.post(f"{API}/customers", json={
        "first_name": "Morgan", "last_name": "Ellis", "email": "morgan.ellis@example.com", "phone": "5125550142",
        "date_of_birth": "1988-04-12", "address_line1": "500 Congress Ave", "city": "Austin", "state": "TX",
        "zip_code": "78701", "credit_tier": "GOOD", "tags": ["PROSPECT"]})
    assert r.status_code == 201, r.text
    customer = r.json()
    await client.patch(f"{API}/leads/{lead['id']}", json={"customer_id": customer["id"]})

    r = await client.post(f"{API}/submissions", json={
        "lead_id": lead["id"], "customer_id": customer["id"], "line_of_business": "PERSONAL_AUTO", "state": "TX",
        "risk_details": AUTO, "external_risk_data": {"mvr_points": 0, "credit_based_insurance_score": 742},
        "requested_effective_date": (date.today() + timedelta(days=14)).isoformat()})
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["status"] == "QUOTED"  # Agent 9 approved, Agent 3 quoted - all inline

    quotes = (await client.get(f"{API}/quotes", params={"submission_id": sub["id"]})).json()["items"]
    assert len(quotes) == 3 and {q["status"] for q in quotes} == {"PRESENTED"}
    assert all(q["producer_id"] == lead["assigned_rep_id"] for q in quotes)  # the rep Agent 10 assigned
    rec = next(q for q in quotes if q["package_tier"] == "RECOMMENDED")

    r = await client.post(f"{API}/quotes/{rec['id']}/bind", json={})
    assert r.status_code == 200, r.text
    bound = r.json()
    assert bound["quote"]["status"] == "BOUND" and bound["policy"]["status"] == "ACTIVE"
    policy = bound["policy"]
    assert policy["total_premium"] == rec["total_premium"] and policy["customer_id"] == customer["id"]
    siblings = (await client.get(f"{API}/quotes", params={"submission_id": sub["id"]})).json()["items"]
    assert sorted(q["status"] for q in siblings) == ["BOUND", "DECLINED", "DECLINED"]
    assert (await client.post(f"{API}/quotes/{rec['id']}/bind", json={})).status_code == 409
    assert (await client.get(f"{API}/leads/{lead['id']}")).json()["status"] == "CONVERTED"
    acct = (await client.get(f"{API}/billing-accounts", params={"policy_id": policy["id"]})).json()["items"]
    assert len(acct) == 1

    # one trace across the whole value chain
    trace = (await client.get(f"{API}/traces/{bound['trace_id']}")).json()
    agents = [run["agent_id"] for run in trace["runs"]]
    assert agents == [AgentId.LEAD_QUALIFICATION.value, AgentId.UNDERWRITING_ASSIST.value,
                      AgentId.QUOTE_RECOMMENDATION.value, AgentId.POLICY_SETUP.value]
    assert all(run["status"] == "COMPLETED" for run in trace["runs"])
    events = [e["event_type"] for e in trace["events"]]
    assert events == ["LEAD_CAPTURED", "LEAD_QUALIFIED", "SUBMISSION_RECEIVED", "RISK_APPROVED", "QUOTE_GENERATED",
                      "QUOTE_BOUND", "POLICY_ISSUED"]
    runs = {run["agent_id"]: run for run in trace["runs"]}
    assert runs[AgentId.QUOTE_RECOMMENDATION.value]["parent_run_id"] == runs[AgentId.UNDERWRITING_ASSIST.value]["id"]
    assert len(trace["audit"]) == 4 and not trace["hitl_tasks"]
    assert all(a["action"] == "RUN_COMPLETED" for a in trace["audit"])
    assert "morgan.ellis@example.com" not in str(trace["audit"])  # PII masked in the audit ledger (GOV-AUTH §5.3)
    verify = (await client.get(f"{API}/audit-logs/verify")).json()
    assert verify["valid"] is True
