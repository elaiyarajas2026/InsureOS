"""Phase 4: Agents 5, 4 and 2 - servicing/retention rule engines, per-agent behaviour on the seeded demo
scenarios, endorsement state updates, HITL resumption, life-event cross-sell fan-out and the renewal sweep.

Named to run after the seed-invariant and acquisition tests, because it mutates the shared seeded database.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app import models as m
from app.agents.registry import get_agent
from app.agents.runtime import hitl
from app.agents.runtime.events import bus
from app.agents.runtime.tools import ToolContext
from app.core import cross_sell, retention, servicing
from app.db import get_sessionmaker
from app.knowledge.citations import cite
from app.schemas.enums import (
    AgentId,
    CreditTier,
    CustomerIntent,
    EventStatus,
    EventType,
    HITLStatus,
    InteractionType,
    LifeEventType,
    LineOfBusiness,
    NotificationStatus,
    PaymentPlan,
    Priority,
    ServiceCaseStatus,
    StaffRole,
    TransactionType,
)

API = "/api/v1"
L = LineOfBusiness
E = LifeEventType
TODAY = date.today()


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


async def policy_of(manifest, key) -> m.Policy:
    return await one(m.Policy, policy_number=manifest[key]["policy_number"])


# ====================================================================== pure rule engines
def test_message_signals_intent_sentiment_and_secondary_signals():
    s = servicing.analyze_message
    assert s("Can I get more time to pay my bill? Payday is next week.").intent is CustomerIntent.BILLING_ISSUE
    assert s("Please raise my collision deductible to $1,000").intent is CustomerIntent.ENDORSEMENT_REQUEST
    assert s("What is the status of my claim CLM-26-000001?").intent is CustomerIntent.CLAIM_STATUS
    assert s("What's my collision deductible?").intent is CustomerIntent.POLICY_INQUIRY
    angry = s("This is ridiculous - my claim took three weeks. I'm getting quotes elsewhere and will cancel.")
    assert angry.intent is CustomerIntent.COMPLAINT_ESCALATION and angry.cancellation_risk and angry.sentiment < 0
    life = s("We just closed on a house in Raleigh and our daughter was born last month!")
    assert set(life.life_events) == {E.NEW_HOME, E.NEW_CHILD} and "LIFE_EVENT" in life.secondary_signals
    assert life.confidence >= 0.8  # life-event news without another intent is still handled autonomously
    loss = s("Someone rear-ended me yesterday at a red light")
    assert loss.new_loss and loss.intent is CustomerIntent.CLAIM_STATUS and "NEW_LOSS" in loss.secondary_signals
    assert s("hello?").confidence < 0.8  # unrecognisable -> a human reads it (GOV-AUTH §2.1)
    assert s("Thanks so much, great service!").sentiment > 0


def _pfacts(**over) -> servicing.PolicyFacts:
    base = dict(line_of_business=L.PERSONAL_AUTO, state="OH", effective_date=TODAY - timedelta(days=100),
                expiration_date=TODAY + timedelta(days=265),
                insured_risks={"drivers": [{"name": "Pat Lee", "age": 40}], "vehicles": [{"vin": "A" * 17}]},
                coverages=[{"code": "COLL", "name": "Collision", "deductible": 500.0}, {"code": "BI", "limit": "100/300"}],
                admitted_states=("OH", "TX", "GA"))
    return servicing.PolicyFacts(**(base | over))


def _req(**kw) -> servicing.EndorsementRequest:
    return servicing.EndorsementRequest(**kw)


def test_endorsement_rules_sv_end():
    chk = servicing.check_endorsement
    ded = lambda amt: _req(endorsement_type="DEDUCTIBLE_CHANGE",  # noqa: E731
                           deductible=servicing.DeductibleChange(coverage_code="COLL", new_deductible=amt))
    assert chk(ded(1000), _pfacts(), TODAY).status == "PROCESSED"
    assert chk(ded(750), _pfacts(), TODAY).status == "REJECTED"                        # not a filed option (§3.5)
    dec = chk(ded(250), _pfacts(open_claims=1), TODAY)
    assert dec.status == "REJECTED" and "SV-END §2.3" in dec.citations                 # decrease with an open claim
    assert chk(ded(250), _pfacts(), TODAY).status == "PROCESSED"
    veh = lambda **v: _req(endorsement_type="VEHICLE_CHANGE", vehicle=servicing.VehicleChange(  # noqa: E731
        **({"vin": "B" * 17, "year": 2025, "make": "Honda", "model": "Civic", "value": 28_000} | v)))
    assert chk(veh(), _pfacts(), TODAY).status == "PROCESSED"
    pricey = chk(veh(value=140_000), _pfacts(), TODAY)
    assert pricey.status == "REFERRED" and pricey.refer_to == "UNDERWRITER"            # > $100k (§3.3)
    assert chk(veh(salvage_title=True), _pfacts(), TODAY).status == "REFERRED"
    five = _pfacts(insured_risks={"drivers": [{"name": "x", "age": 40}], "vehicles": [{"vin": str(i) * 17} for i in range(5)]})
    assert chk(veh(), five, TODAY).status == "REFERRED"                                # would be 6 vehicles
    assert chk(veh(vin=None), _pfacts(), TODAY).status == "NEEDS_INFO"
    teen = chk(_req(endorsement_type="DRIVER_CHANGE", driver=servicing.DriverChange(name="Jo Lee", age=17)), _pfacts(), TODAY)
    assert teen.status == "REFERRED" and teen.refer_to == "UNDERWRITER"                # under 21 (§3.4)
    move = _req(endorsement_type="ADDRESS_CHANGE", address=servicing.AddressChange(line1="1 Main St", city="Austin", state="TX",
                                                                                   zip_code="78701"))
    assert chk(move, _pfacts(), TODAY).refer_to == "SALES"                             # new state = new policy (§3.1)
    assert chk(ded(1000).model_copy(update={"effective_date": TODAY - timedelta(days=45)}), _pfacts(), TODAY).status == "REFERRED"
    assert chk(ded(1000).model_copy(update={"effective_date": TODAY + timedelta(days=90)}), _pfacts(), TODAY).status == "REJECTED"
    past_due = chk(ded(1000), _pfacts(past_due_amount=120.0), TODAY)
    assert past_due.status == "REFERRED" and "SV-END §2.4" in past_due.citations      # past-due balance (§2.4)
    for ref in ("SV-END §2.2", "SV-END §2.3", "SV-END §2.4", "SV-END §3.1", "SV-END §3.3", "SV-END §3.4", "SV-END §3.5"):
        assert cite(ref)


def test_endorsement_extraction_and_pure_apply():
    req = servicing.extract_endorsement("Add my 2025 Honda Civic VIN 1HGCV1F34SA012345 worth $28,000, financed with Ally Bank.",
                                        L.PERSONAL_AUTO, TODAY)
    assert req.endorsement_type == "VEHICLE_CHANGE" and req.vehicle.vin == "1HGCV1F34SA012345"
    assert req.vehicle.value == 28_000 and req.vehicle.lienholder == "Ally Bank"
    drv = servicing.extract_endorsement("Please add my son Jake Lee, age 17, as a driver", L.PERSONAL_AUTO, TODAY)
    assert drv.driver.name == "Jake Lee" and drv.driver.age == 17 and drv.driver.relationship == "CHILD"
    mort = servicing.extract_endorsement("We refinanced; the new mortgagee is Wells Fargo Home Mortgage.", L.HOMEOWNERS, TODAY)
    assert mort.endorsement_type == "MORTGAGEE_CHANGE" and mort.interest.name == "Wells Fargo Home Mortgage"
    risks = {"vehicles": [{"vin": "A" * 17, "lienholder": None}], "drivers": [{"name": "Pat"}]}
    covs = [{"code": "COLL", "name": "Collision", "deductible": 500.0}]
    r2, c2, i2, summary = servicing.apply_endorsement(req, risks, covs, [], L.PERSONAL_AUTO)
    assert len(r2["vehicles"]) == 2 and len(risks["vehicles"]) == 1                    # inputs untouched
    assert i2 == [{"type": "LIENHOLDER", "name": "Ally Bank", "vin": "1HGCV1F34SA012345"}] and "Civic" in summary
    assert servicing.prorate(365.0, TODAY, TODAY - timedelta(days=100), TODAY + timedelta(days=265)) == pytest.approx(265.0, abs=1)


def _bfacts(**over) -> servicing.BillingFacts:
    base = dict(state="GA", status="GRACE_PERIOD", past_due_amount=174.27, balance_due=174.27, next_due_date=TODAY,
                grace_period_end=TODAY + timedelta(days=7), grace_extensions_used_12m=0, fee_waivers_used_12m=0,
                nsf_count_12m=0, nsf_within_6m=False, tenure_years=4.0, current_last_6m=True, unwaived_fee=15.0)
    return servicing.BillingFacts(**(base | over))


def test_billing_relief_rules_sv_bil():
    g = servicing.grace_extension(_bfacts(), TODAY)
    assert g.approved and g.new_due_date == TODAY + timedelta(days=17) and g.citation == "SV-BIL §3.3"
    assert not servicing.grace_extension(_bfacts(grace_extensions_used_12m=1), TODAY).approved
    nsf = servicing.grace_extension(_bfacts(nsf_within_6m=True), TODAY)
    assert not nsf.approved and nsf.requires_specialist
    assert servicing.fee_waiver(_bfacts()).approved
    assert not servicing.fee_waiver(_bfacts(tenure_years=1.5)).approved                # < 2 years (§4.3)
    assert not servicing.fee_waiver(_bfacts(fee_waivers_used_12m=1)).approved
    assert not servicing.fee_waiver(_bfacts(unwaived_fee=None)).approved
    link = servicing.payment_link(_bfacts())
    assert link.approved and link.amount == 174.27 and "72 hours" in link.details


def _rfacts(**over) -> retention.RenewalFacts:
    base = dict(line_of_business=L.PERSONAL_AUTO, current_premium=1000.0, renewal_premium=1240.0, days_to_expiry=88,
                tenure_years=2.1, active_lines=["PERSONAL_AUTO"], payment_plan=PaymentPlan.MONTHLY, autopay=False,
                telematics_enrolled=False, engagement_score=21.0, homeowner=False, complaints_180d=1,
                worst_sentiment_180d=-0.7, collision_deductible=500.0, physical_damage_premium=400.0)
    return retention.RenewalFacts(**(base | over))


def test_churn_model_offers_and_cadence():
    high = retention.churn_score(_rfacts())
    assert high.tier == "HIGH" and high.score > 80 and high.band == "OVER_15"
    low = retention.churn_score(_rfacts(renewal_premium=1030.0, tenure_years=8, active_lines=["PERSONAL_AUTO", "HOMEOWNERS"],
                                        autopay=True, engagement_score=82, complaints_180d=0, worst_sentiment_180d=None))
    assert low.tier == "LOW" and low.score < 20
    assert retention.retention_probability(90, 0.8) == pytest.approx(0.6 * 0.1 + 0.4 * 0.8, abs=0.001)
    assert [retention.price_shock_band(x) for x in (0.03, 0.1, 0.2, 0.3)] == ["NONE", "MODERATE", "HIGH", "SEVERE"]
    assert [retention.sweep_window(d) for d in (10, 45, 88, 120)] == ["T-30", "T-60", "T-90", "ON_DEMAND"]
    offers = {o.offer_code: o for o in retention.retention_offers(_rfacts(), "HIGH")}
    assert {"MULTI_POLICY", "TELEMATICS", "DEDUCTIBLE_ADJUSTMENT", "PAY_PLAN_SWITCH", "DISCRETIONARY_CREDIT"} <= set(offers)
    credit = offers["DISCRETIONARY_CREDIT"]
    assert credit.discount_pct == pytest.approx(0.114) and credit.requires_supervisor_approval  # > 10% (PC-CAT §5.2)
    small = {o.offer_code: o for o in retention.retention_offers(_rfacts(renewal_premium=1150.0), "HIGH")}
    assert not small["DISCRETIONARY_CREDIT"].requires_supervisor_approval              # 6% within authority
    assert retention.retention_offers(_rfacts(renewal_premium=1020.0), "LOW") == []
    exp = TODAY + timedelta(days=88)
    assert retention.outreach_plan("HIGH", 88, [], exp).notice_status == "SUPPRESSED_FOR_AGENT_OUTREACH"
    assert retention.outreach_plan("LOW", 60, [], exp).notice_status == "SCHEDULED"
    assert retention.outreach_plan("MEDIUM", 20, [], exp).notice_status == "SENT"
    assert retention.outreach_plan("LOW", 120, [], exp).notice_status == "NOT_DUE"


def _household(**over) -> cross_sell.Household:
    auto = cross_sell.InForceLine(L.PERSONAL_AUTO, "PA-1", 2000.0, [{"code": "BI", "limit": "100/300"}],
                                  {"drivers": [{"age": 34}], "vehicles": [{"vin": "A" * 17, "lienholder": "Ally"}]},
                                  ["MULTI_POLICY"])
    renters = cross_sell.InForceLine(L.RENTERS, "HO-1", 150.0, [{"code": "COV_E", "limit": "100,000"}], {}, ["MULTI_POLICY"])
    base = dict(customer_id="c1", state="NC", zip_code="27601", city="Raleigh", homeowner=True, marital_status="MARRIED",
                dependents=1, household_size=3, annual_income=138_000.0, age=34, credit_tier=CreditTier.GOOD,
                tenure_years=3.0, engagement_score=60.0, lines=[auto, renters],
                life_events=[{"type": "NEW_HOME", "date": (TODAY - timedelta(days=6)).isoformat()},
                             {"type": "NEW_CHILD", "date": (TODAY - timedelta(days=40)).isoformat()}], as_of=TODAY)
    return cross_sell.Household(**(base | over))


def test_cross_sell_gaps_recommendations_and_bundles():
    h = _household()
    gaps = cross_sell.detect_gaps(h)
    codes = [g.code for g in gaps]
    assert codes[:2] == ["DWELLING_UNINSURED", "NO_LIFE_COVERAGE"] and "LIABILITY_EXPOSURE" in codes
    recs = cross_sell.recommend(h, gaps)
    lobs = [r.line_of_business for r in recs]
    assert lobs[:3] == [L.HOMEOWNERS, L.TERM_LIFE, L.UMBRELLA]
    assert any(r.upsell and "250/500" in r.rationale for r in recs)                    # umbrella needs 250/500 underlying
    ho = recs[0]
    assert ho.estimated_annual_premium > 0 and ho.bundle_savings > 0 and ho.assumptions["coverage_a_dwelling"] >= 250_000
    life = recs[1]
    assert life.assumptions["face_amount"] == 1_400_000.0                              # ~10x income, rounded
    b = cross_sell.bundles(h, recs)
    assert L.RENTERS not in b[0]["lines"] and L.HOMEOWNERS in b[0]["lines"]            # home replaces renters
    assert cross_sell.priority(h, gaps) is Priority.URGENT and cross_sell.propensity(h, gaps) > 0.6
    covered = _household(lines=[], homeowner=False, dependents=0, annual_income=40_000.0, life_events=[])
    assert cross_sell.detect_gaps(covered) == [] and cross_sell.priority(covered, []) is Priority.LOW
    merged = cross_sell.merge_life_events(h.life_events, [E.NEW_HOME, E.MARRIAGE], TODAY, "TEST")
    assert [e["type"] for e in merged] == ["NEW_HOME", "NEW_CHILD", "MARRIAGE"]        # NEW_HOME deduped (90 days)


# ====================================================================== Agent 2 - renewal
async def test_agent2_high_churn_goes_to_supervisor_then_credit_applies(manifest):
    pol = await policy_of(manifest, "HIGH_CHURN_RENEWAL")
    res = await get_agent(AgentId.RENEWAL_RECOMMENDATION).run({"policy_id": pol.id, "sweep_window": "T-90"})
    out = res.output
    assert out.risk_tier == "HIGH" and out.high_risk_outreach_flag and out.churn_risk_score >= 80
    assert out.premium_change_impact_summary.change_pct == pytest.approx(24.0, abs=0.1)
    assert out.premium_change_impact_summary.price_shock_band == "HIGH"
    assert out.automated_notice_status == "SUPPRESSED_FOR_AGENT_OUTREACH"
    codes = {o.offer_code: o for o in out.personalized_retention_offers}
    assert codes["DISCRETIONARY_CREDIT"].requires_supervisor_approval and "TELEMATICS" in codes
    assert res.requires_human_approval and out.outreach_task_id == res.hitl_task_id
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.task_type == "RETENTION_DISCOUNT_APPROVAL" and task.assigned_role is StaffRole.SUPERVISOR
    assert task.proposed_action["output"]["outreach_task_id"] == task.id
    assert "PC-CAT §5.2 Discretionary Credit Authority" in res.citations
    assert await one(m.Notification, idempotency_key=f"retention-offer:{pol.id}:{pol.expiration_date.isoformat()}") is None
    with pytest.raises(hitl.HITLForbidden):  # a retention specialist cannot approve credit above their authority
        await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=(await staff(StaffRole.RETENTION_SPECIALIST)).id)
    await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=(await staff(StaffRole.SUPERVISOR)).id,
                       feedback="Approved: long claim delay justifies the credit.")
    after = await one(m.Policy, id=pol.id)
    credit = next(d for d in after.discounts if d.get("code") == "DISCRETIONARY_CREDIT")
    assert after.renewal_premium == pytest.approx(pol.renewal_premium * (1 - credit["pct"]), abs=0.02)
    assert await one(m.Notification, idempotency_key=f"retention-offer:{pol.id}:{pol.expiration_date.isoformat()}")


async def test_agent2_low_churn_schedules_the_automated_notice(manifest):
    pol = await policy_of(manifest, "LOW_CHURN_RENEWAL")
    res = await get_agent(AgentId.RENEWAL_RECOMMENDATION).run({"policy_id": pol.id, "sweep_window": "T-60"})
    out = res.output
    assert out.risk_tier == "LOW" and not res.requires_human_approval and out.outreach_task_id is None
    assert out.automated_notice_status == "SCHEDULED" and out.retention_probability > 0.9
    note = await one(m.Notification, idempotency_key=f"renewal-notice:{pol.id}:{pol.expiration_date.isoformat()}")
    assert note.status is NotificationStatus.QUEUED and note.template == "RENEWAL_NOTICE"
    again = await get_agent(AgentId.RENEWAL_RECOMMENDATION).run({"policy_id": pol.id, "sweep_window": "T-60"})
    assert again.output.automated_notice_status == "SCHEDULED"
    assert len(await many(m.Notification, m.Notification.idempotency_key.like(f"renewal-notice:{pol.id}%"))) == 1


# ====================================================================== Agent 4 - cross-sell
async def test_agent4_life_event_cross_sell_launches_one_campaign(manifest):
    pol = await policy_of(manifest, "LIFE_EVENT_CROSS_SELL")
    agent = get_agent(AgentId.UPSELL_CROSS_SELL)
    res = await agent.run({"customer_id": pol.customer_id, "trigger_event": "LIFE_EVENT", "life_events": ["NEW_HOME", "NEW_CHILD"]})
    out = res.output
    assert not res.requires_human_approval and out.outreach_priority is Priority.URGENT
    gaps = [g.gap for g in out.coverage_gap_analysis]
    assert gaps[0] == "Home is not insured" and out.coverage_gap_analysis[0].severity == "HIGH"
    lobs = [r.line_of_business for r in out.upsell_cross_sell_recommendations]
    assert lobs[:2] == [L.HOMEOWNERS, L.TERM_LIFE]
    assert all(r.citation and r.citation.startswith("PC-CAT §4") for r in out.upsell_cross_sell_recommendations)
    assert out.personalized_product_bundles and out.conversion_propensity_score > 0.6
    note = out.campaign_trigger_notification
    assert note["triggered"] and note["customer_notification_status"] == "SENT" and not note["duplicate"]
    camp = await one(m.CRMInteraction, id=note["campaign_id"])
    assert camp.interaction_type is InteractionType.CAMPAIGN and camp.meta["priority"] == "URGENT"
    again = await agent.run({"customer_id": pol.customer_id, "trigger_event": "LIFE_EVENT", "life_events": ["NEW_HOME"]})
    assert again.output.campaign_trigger_notification["duplicate"] is True             # no second contact
    n = await many(m.CRMInteraction, m.CRMInteraction.customer_id == pol.customer_id,
                   m.CRMInteraction.interaction_type == InteractionType.CAMPAIGN)
    assert len(n) == 1


# ====================================================================== Agent 5 - customer service
async def test_agent5_grace_extension_then_exception_escalates(manifest):
    pol = await policy_of(manifest, "BILLING_GRACE_PERIOD")
    acct = await one(m.BillingAccount, policy_id=pol.id)
    a5 = get_agent(AgentId.CUSTOMER_SERVICE)
    res = await a5.run({"customer_id": pol.customer_id, "channel": "WEB_CHAT",
                        "message": "Money is tight until payday - can I get a little more time to pay my bill?"})
    out = res.output
    pay = out.payment_resolution_recommendation
    assert out.intent_classification is CustomerIntent.BILLING_ISSUE and out.inquiry_resolution_status == "RESOLVED"
    assert pay.action == "GRACE_EXTENSION" and pay.approved and pay.rule_citation == "SV-BIL §3.3 Grace Extension"
    after = await one(m.BillingAccount, policy_id=pol.id)
    assert after.grace_period_end == pay.new_due_date == max(acct.grace_period_end, TODAY) + timedelta(days=10)
    assert after.grace_extensions_used_12m == acct.grace_extensions_used_12m + 1
    assert await many(m.Notification, m.Notification.policy_id == pol.id, m.Notification.template == "PAYMENT_LINK")
    case = await one(m.ServiceCase, case_number=out.human_escalation_packet.service_case_number)
    assert case.status is ServiceCaseStatus.RESOLVED and [t["role"] for t in case.transcript] == ["customer", "agent"]
    second = await a5.run({"customer_id": pol.customer_id, "channel": "WEB_CHAT", "message": "Can I get another extension?"})
    assert second.requires_human_approval and second.output.inquiry_resolution_status == "ESCALATED"
    task = await one(m.HITLTask, id=second.hitl_task_id)
    assert task.task_type == "BILLING_EXCEPTION" and task.assigned_role is StaffRole.SERVICE_SPECIALIST
    case2 = await one(m.ServiceCase, case_number=second.output.human_escalation_packet.service_case_number)
    assert case2.status is ServiceCaseStatus.ESCALATED and case2.assigned_to is not None   # interim case, before approval
    assert (await one(m.BillingAccount, policy_id=pol.id)).grace_extensions_used_12m == 1    # nothing applied yet


async def test_agent5_deductible_endorsement_updates_policy_and_billing(manifest):
    pol = await policy_of(manifest, "LOW_CHURN_RENEWAL")
    res = await get_agent(AgentId.CUSTOMER_SERVICE).run({
        "customer_id": pol.customer_id, "policy_number": pol.policy_number, "channel": "WEB_CHAT",
        "message": "Please raise my collision deductible to $1,000."})
    e = res.output.endorsement_processing_result
    assert e.endorsement_type == "DEDUCTIBLE_CHANGE" and e.status == "PROCESSED" and e.premium_change < 0
    assert e.rule_citation == "SV-END §3.5 Deductible Change" and not res.requires_human_approval
    after = await one(m.Policy, id=pol.id)
    assert next(c for c in after.coverages if c["code"] == "COLL")["deductible"] == 1000.0
    entry = after.endorsements[-1]
    assert entry["code"] == "DEDUCTIBLE_CHANGE" and entry["premium_change"] == e.premium_change
    assert after.total_premium == pytest.approx(pol.total_premium + e.premium_change, abs=0.01)
    assert any(d["document_type"] == "ENDORSEMENT" for d in entry["documents"])
    acct = await one(m.BillingAccount, policy_id=pol.id)
    assert await many(m.BillingTransaction, m.BillingTransaction.billing_account_id == acct.id,
                      m.BillingTransaction.transaction_type == TransactionType.REFUND)
    ev = await many(m.PlatformEvent, m.PlatformEvent.event_type == EventType.ENDORSEMENT_PROCESSED,
                    m.PlatformEvent.entity_id == pol.id)
    assert ev and ev[0].trace_id == res.trace_id
    # the endorsement tool is idempotent per endorsement id
    async with get_sessionmaker()() as s:
        ctx = ToolContext(s, res.trace_id, AgentId.CUSTOMER_SERVICE, None, frozenset({"process_routine_endorsement"}), phase="act")
        again = await ctx.call("process_routine_endorsement", {
            "policy_id": pol.id, "endorsement_id": entry["endorsement_id"], "effective_date": entry["effective_date"],
            "premium_change": entry["premium_change"], "request": {"endorsement_type": "DEDUCTIBLE_CHANGE",
                                                                   "deductible": {"coverage_code": "COLL", "new_deductible": 1000}}})
        assert again.duplicate
    assert len((await one(m.Policy, id=pol.id)).endorsements) == len(after.endorsements)


async def test_agent5_teen_driver_referred_to_underwriter_then_applied(manifest):
    pol = await policy_of(manifest, "LOW_CHURN_RENEWAL")
    drivers = len(pol.insured_risks["drivers"])
    res = await get_agent(AgentId.CUSTOMER_SERVICE).run({
        "customer_id": pol.customer_id, "policy_number": pol.policy_number, "channel": "EMAIL",
        "message": "Please add my grandson Jake Cruz, age 17, as a driver on my car policy."})
    out = res.output
    assert out.inquiry_resolution_status == "REFERRED" and out.endorsement_processing_result.status == "REFERRED"
    assert res.requires_human_approval and out.human_escalation_packet.escalate
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.task_type == "ENDORSEMENT_REFERRAL" and task.assigned_role is StaffRole.UNDERWRITER
    assert len((await one(m.Policy, id=pol.id)).insured_risks["drivers"]) == drivers   # held until approval
    await hitl.resolve(task.id, decision=HITLStatus.APPROVED, reviewer_id=(await staff(StaffRole.UNDERWRITER)).id,
                       feedback="Good student; approve with driver training discount review at renewal.")
    after = await one(m.Policy, id=pol.id)
    assert len(after.insured_risks["drivers"]) == drivers + 1 and after.insured_risks["drivers"][-1]["name"] == "Jake Cruz"
    case = await one(m.ServiceCase, case_number=out.human_escalation_packet.service_case_number)
    assert case.status is ServiceCaseStatus.RESOLVED
    assert await one(m.Notification, idempotency_key=f"cs-followup:{case.id}")


async def test_agent5_complaint_with_cancellation_goes_to_retention(manifest):
    pol = await policy_of(manifest, "HIGH_CHURN_RENEWAL")
    res = await get_agent(AgentId.CUSTOMER_SERVICE).run({
        "customer_id": pol.customer_id, "channel": "VOICE",
        "message": "This is ridiculous. My renewal went up 24% after you took three weeks on my claim. "
                   "I'm getting quotes elsewhere and will cancel."})
    out = res.output
    assert out.intent_classification is CustomerIntent.COMPLAINT_ESCALATION and "CANCELLATION_RISK" in out.secondary_signals
    assert out.inquiry_resolution_status == "ESCALATED" and out.human_escalation_packet.escalate
    assert out.human_escalation_packet.sentiment < 0 and "sorry" in out.customer_facing_response.lower()
    task = await one(m.HITLTask, id=res.hitl_task_id)
    assert task.assigned_role is StaffRole.RETENTION_SPECIALIST and task.priority in (Priority.HIGH, Priority.URGENT)
    case = await one(m.ServiceCase, case_number=out.human_escalation_packet.service_case_number)
    assert case.status is ServiceCaseStatus.ESCALATED and case.intent is CustomerIntent.COMPLAINT_ESCALATION
    log = await many(m.CRMInteraction, m.CRMInteraction.customer_id == pol.customer_id,
                     m.CRMInteraction.interaction_type == InteractionType.COMPLAINT)
    assert any(x.meta.get("run_id") == res.run_id for x in log)


async def test_agent5_requires_identity_verification(manifest):
    pol = await policy_of(manifest, "BILLING_GRACE_PERIOD")
    before = await one(m.BillingAccount, policy_id=pol.id)
    res = await get_agent(AgentId.CUSTOMER_SERVICE).run({
        "policy_number": pol.policy_number, "channel": "SMS", "message": "Please give me more time to pay."})
    assert res.output.inquiry_resolution_status == "PENDING_CUSTOMER"
    assert "date of birth" in res.output.customer_facing_response
    assert res.output.payment_resolution_recommendation is None
    after = await one(m.BillingAccount, policy_id=pol.id)
    assert after.grace_period_end == before.grace_period_end
    anon = await get_agent(AgentId.CUSTOMER_SERVICE).run({"channel": "WEB_CHAT", "message": "hello?"})
    assert anon.output.inquiry_resolution_status == "PENDING_CUSTOMER" and anon.output.human_escalation_packet.service_case_number is None


# ====================================================================== orchestration through the API
async def test_e2e_message_life_event_fans_out_to_cross_sell(client, manifest):
    """POST message -> CUSTOMER_MESSAGE_RECEIVED -> Agent 5 -> LIFE_EVENT_DETECTED -> Agent 4 -> campaign (one trace)."""
    pol = await policy_of(manifest, "HIGH_CHURN_RENEWAL")  # renter, single-line auto
    r = await client.post(f"{API}/customers/{pol.customer_id}/messages",
                          json={"message": "Big news - we just bought our first house and closed on it this week!",
                                "channel": "WEB_CHAT", "conversation_id": "conv-e2e-1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run_status"] == "COMPLETED" and body["output"]["secondary_signals"] == ["LIFE_EVENT"]
    trace = body["trace_id"]
    cust = await one(m.Customer, id=pol.customer_id)
    assert cust.homeowner and any(e["type"] == "NEW_HOME" for e in cust.life_events)
    runs = await many(m.AgentRun, m.AgentRun.trace_id == trace, order=m.AgentRun.started_at)
    assert [x.agent_id for x in runs] == [AgentId.CUSTOMER_SERVICE, AgentId.UPSELL_CROSS_SELL]
    xs = runs[1].output_payload["output"]
    assert xs["upsell_cross_sell_recommendations"][0]["line_of_business"] == "HOMEOWNERS"
    assert xs["campaign_trigger_notification"]["triggered"]
    ev = await one(m.PlatformEvent, id=body["event_id"])
    assert ev.status is EventStatus.PROCESSED


async def test_e2e_new_loss_emits_loss_reported(client, manifest):
    pol = await policy_of(manifest, "LOW_CHURN_RENEWAL")
    r = await client.post(f"{API}/customers/{pol.customer_id}/messages",
                          json={"message": "Someone rear-ended me yesterday at a red light and my bumper is crushed.",
                                "channel": "SMS", "policy_number": pol.policy_number})
    body = r.json()
    assert r.status_code == 200 and "NEW_LOSS" in body["output"]["secondary_signals"]
    ev = (await many(m.PlatformEvent, m.PlatformEvent.event_type == EventType.LOSS_REPORTED,
                     m.PlatformEvent.trace_id == body["trace_id"]))[0]
    assert ev.payload["policy_number"] == pol.policy_number and ev.payload["channel"] == "MOBILE_APP"
    assert ev.dispatch_log[0]["agent_id"] == AgentId.FNOL_INTAKE  # Phase 5 agent: delivered once implemented


async def test_api_life_event_webhook_triggers_agent4(client, manifest, seeded):
    cust = (await many(m.Customer, m.Customer.homeowner.is_(False), m.Customer.dependents == 0,
                       m.Customer.customer_type == "INDIVIDUAL", order=m.Customer.customer_number))[3]
    r = await client.post(f"{API}/customers/{cust.customer_number}/life-events",
                          json={"life_events": ["NEW_CHILD"], "source": "CRM_WEBHOOK"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run_status"] == "COMPLETED" and body["output"]["coverage_gap_analysis"]
    assert any(g["gap"].startswith("No life insurance") for g in body["output"]["coverage_gap_analysis"])
    assert (await client.post(f"{API}/customers/nope/life-events", json={"life_events": ["NEW_CHILD"]})).status_code == 404


async def test_renewal_sweep_is_idempotent_per_window(client):
    dry = (await client.post(f"{API}/renewals/sweep", json={"limit": 12, "dry_run": True})).json()
    assert dry["emitted"] == 0 and all(i["status"] == "PLANNED" for i in dry["items"])
    r = await client.post(f"{API}/renewals/sweep", json={"limit": 12})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["candidates"] == 12 and rep["emitted"] + rep["duplicates"] == 12
    assert all(i["days_to_expiry"] <= 90 and i["window"] in ("T-30", "T-60", "T-90") for i in rep["items"])
    done = [i for i in rep["items"] if i["status"] == "EMITTED"]
    assert done and all(i["run_status"] == "COMPLETED" and i["risk_tier"] for i in done)
    assert sum(rep["by_tier"].values()) == len([i for i in rep["items"] if i["risk_tier"]])
    for i in done:
        assert (i["hitl_task_id"] is not None) == (i["risk_tier"] == "HIGH")
    again = (await client.post(f"{API}/renewals/sweep", json={"limit": 12})).json()
    assert again["emitted"] == 0 and again["duplicates"] == 12
    async with get_sessionmaker()() as s:
        n = (await s.execute(select(func.count()).select_from(m.AgentRun).where(
            m.AgentRun.agent_id == AgentId.RENEWAL_RECOMMENDATION,
            m.AgentRun.trigger == f"event:{EventType.RENEWAL_WINDOW_REACHED}"))).scalar_one()
    assert n == len(done)


async def test_registry_lists_phase4_agents():
    from app.agents.registry import implemented
    assert {AgentId.CUSTOMER_SERVICE, AgentId.UPSELL_CROSS_SELL, AgentId.RENEWAL_RECOMMENDATION} <= set(implemented())
