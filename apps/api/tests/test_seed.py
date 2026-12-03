"""Verifies the database seeds cleanly: integrity, business invariants, determinism and demo scenarios."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app import models as m
from app.core import rules
from app.core.catalog import get_product
from app.db import Base
from app.schemas.enums import (
    BillingStatus, ClaimStatus, FraudRiskClass, InstallmentStatus, LeadStatus, LineOfBusiness, PolicyStatus, QuoteStatus,
    SIUCaseStatus, SubmissionStatus, TransactionType,
)
from app.schemas.risk import validate_risk_details
from app.seed.generator import DEMO_SCENARIOS, SeedGenerator
from app.seed.run import AlreadySeededError, seed_database
from tests.conftest import AS_OF, SEED

GOVERNANCE_TABLES = {"agent_runs", "agent_audit_logs", "hitl_tasks", "platform_events"}  # written only by the agent runtime


async def all_rows(session, model):
    return (await session.execute(select(model))).scalars().all()


# ------------------------------------------------------------------------------ volume & integrity
def test_every_core_table_is_populated(seeded):
    counts = seeded["counts"]
    for table, n in counts.items():
        if table in GOVERNANCE_TABLES:
            assert n == 0, f"{table} must not be written by the seeder (agent runtime only)"
        else:
            assert n > 0, f"{table} is empty"
    assert counts["customers"] >= 300
    assert counts["policies"] >= 400
    assert counts["claims"] >= 120
    assert counts["leads"] == 150
    assert counts["submissions"] == 80
    assert counts["products"] == len(LineOfBusiness)


async def test_foreign_keys_all_resolve(session):
    """Explicit orphan check for every FK column (in addition to DB-enforced constraints)."""
    for table in Base.metadata.sorted_tables:
        for col in table.columns:
            for fk in col.foreign_keys:
                parent = fk.column
                orphan_q = (select(func.count()).select_from(table)
                            .where(col.is_not(None), ~col.in_(select(parent))))
                assert (await session.execute(orphan_q)).scalar_one() == 0, f"orphans in {table.name}.{col.name}"


async def test_json_references_resolve(session):
    providers = {p.id for p in await all_rows(session, m.ServiceProvider)}
    for claim in await all_rows(session, m.Claim):
        assert set(claim.provider_ids) <= providers, claim.claim_number


async def test_business_numbers_unique_and_sequences_ahead(session):
    pairs = [(m.Customer.customer_number, "customer"), (m.Policy.policy_number, "policy"), (m.Claim.claim_number, "claim"),
             (m.Quote.quote_number, "quote"), (m.Lead.lead_number, "lead"), (m.Submission.submission_number, "submission")]
    seqs = {s.name: s.next_value for s in await all_rows(session, m.IdSequence)}
    for col, kind in pairs:
        values = (await session.execute(select(col))).scalars().all()
        assert len(values) == len(set(values)), f"duplicate {kind} numbers"
        max_used = max(int(v.rsplit("-", 1)[1]) for v in values)
        assert seqs[kind] > max_used, f"sequence {kind} would collide with seeded numbers"


# ------------------------------------------------------------------------------ contract validity
async def test_risk_details_validate_against_contracts(session):
    for sub in await all_rows(session, m.Submission):
        validate_risk_details(sub.line_of_business, sub.risk_details)
    for pol in await all_rows(session, m.Policy):
        validate_risk_details(pol.line_of_business, pol.insured_risks)


async def test_products_match_catalog(session):
    for prod in await all_rows(session, m.Product):
        cat = get_product(prod.line_of_business)
        assert prod.product_code == cat.product_code
        assert set(prod.eligible_states) <= set(rules.LICENSED_STATES)
    ho = (await session.execute(select(m.Product).where(m.Product.line_of_business == LineOfBusiness.HOMEOWNERS))).scalar_one()
    assert "CA" not in ho.eligible_states  # UW-GEN §2.2


# ------------------------------------------------------------------------------ policy admin
async def test_policy_invariants(session):
    customers = {c.id: c for c in await all_rows(session, m.Customer)}
    for p in await all_rows(session, m.Policy):
        c = customers[p.customer_id]
        assert p.expiration_date > p.effective_date
        assert p.original_inception_date <= p.effective_date
        assert c.customer_since <= p.original_inception_date, p.policy_number
        assert p.state in rules.LICENSED_STATES
        assert p.state in get_product(p.line_of_business).eligible_states, p.policy_number
        assert p.policy_number.startswith(get_product(p.line_of_business).product_code.split("-")[0] + f"-{p.state}-")
        assert p.total_premium >= get_product(p.line_of_business).min_premium
        assert round(sum(cv["premium"] for cv in p.coverages), 2) > 0
        if p.status is PolicyStatus.ACTIVE:
            assert p.effective_date <= AS_OF < p.expiration_date, p.policy_number
        if p.status is PolicyStatus.CANCELLED:
            assert p.cancelled_at is not None and p.cancellation_reason
        if p.renewal_premium is not None:
            assert p.status is PolicyStatus.ACTIVE and (p.expiration_date - AS_OF).days <= 120


async def test_renewal_pipeline_has_t90_candidates(session):
    window = (await session.execute(select(func.count()).select_from(m.Policy).where(
        m.Policy.status == PolicyStatus.ACTIVE, m.Policy.expiration_date <= AS_OF + timedelta(days=90)))).scalar_one()
    assert window >= 40
    outcomes = Counter(o.outcome for o in await all_rows(session, m.RenewalOutcome))
    assert len(outcomes) >= 3  # renewed + lapsed/shopped signals for churn modelling


# ------------------------------------------------------------------------------ billing
async def test_billing_ledgers_reconcile(session):
    policies = {p.id: p for p in await all_rows(session, m.Policy)}
    accounts = await all_rows(session, m.BillingAccount)
    assert {a.policy_id for a in accounts} == set(policies), "every policy has exactly one billing account"
    inst_by = defaultdict(list)
    for i in await all_rows(session, m.BillingInstallment):
        inst_by[i.billing_account_id].append(i)
    txn_by = defaultdict(list)
    for t in await all_rows(session, m.BillingTransaction):
        txn_by[t.billing_account_id].append(t)
    for a in accounts:
        p = policies[a.policy_id]
        inst = inst_by[a.id]
        assert round(sum(i.amount for i in inst), 2) == pytest.approx(p.total_premium, abs=0.01), a.account_number
        assert a.balance_due == pytest.approx(a.total_billed - a.total_paid, abs=0.01)
        assert round(sum(t.amount for t in txn_by[a.id]), 2) == pytest.approx(a.balance_due, abs=0.01), a.account_number
        charges = sum(t.amount for t in txn_by[a.id] if t.transaction_type is not TransactionType.PAYMENT)
        assert charges == pytest.approx(a.total_billed, abs=0.01)
        past_due = sum(i.amount + i.installment_fee for i in inst if i.status is InstallmentStatus.PAST_DUE)
        assert a.past_due_amount == pytest.approx(past_due, abs=0.01)
        assert all(i.due_date > AS_OF for i in inst if i.status is InstallmentStatus.SCHEDULED)
        if a.status is BillingStatus.GRACE_PERIOD:
            assert a.grace_period_end >= AS_OF and a.past_due_amount > 0
        if a.status is BillingStatus.CURRENT:
            assert a.past_due_amount == 0
        if p.status is PolicyStatus.CANCELLED:
            assert a.status is BillingStatus.CANCELLED_NONPAY


# ------------------------------------------------------------------------------ claims & SIU
async def test_claims_are_consistent_with_policies_and_rules(session):
    policies = {p.id: p for p in await all_rows(session, m.Policy)}
    for c in await all_rows(session, m.Claim):
        p = policies[c.policy_id]
        assert c.customer_id == p.customer_id and c.line_of_business == p.line_of_business
        assert p.effective_date <= c.loss_date < p.expiration_date, c.claim_number
        assert c.loss_date <= AS_OF and c.reported_at.date() >= c.loss_date
        if c.fraud_score is not None:
            assert c.fraud_risk_classification is rules.fraud_class_for_score(c.fraud_score), c.claim_number
        if c.severity_level is not None:
            assert c.severity_level is rules.severity_for_amount(c.estimated_loss_amount)
        if c.stp_eligible:
            assert not c.injuries_reported and not c.attorney_represented
            assert c.fraud_risk_classification is FraudRiskClass.LOW
            assert c.estimated_loss_amount <= max(rules.STP_MAX_AMOUNT.values())
        if c.status is ClaimStatus.REGISTERED:
            assert c.complexity_tier is None and c.fraud_score is None, "unprocessed claims are left for Agents 7/8"
        if c.status in (ClaimStatus.SETTLED, ClaimStatus.CLOSED_DENIED, ClaimStatus.CLOSED_NO_PAY):
            assert c.closed_at is not None
        if c.status is ClaimStatus.CLOSED_DENIED:
            assert c.paid_amount == 0


async def test_siu_feedback_loop_history(session):
    cases = await all_rows(session, m.SIUCase)
    dispositions = Counter(c.disposition.value for c in cases if c.disposition)
    assert dispositions["CONFIRMED_FRAUD"] >= 3 and dispositions["FALSE_POSITIVE"] >= 3 and dispositions["INCONCLUSIVE"] >= 1
    claims = {c.id: c for c in await all_rows(session, m.Claim)}
    for case in cases:
        if case.status is SIUCaseStatus.INVESTIGATING:
            assert claims[case.claim_id].payment_hold and claims[case.claim_id].status is ClaimStatus.SIU_INVESTIGATION
        if case.disposition and case.disposition.value == "CONFIRMED_FRAUD":
            assert case.amount_saved > 0


async def test_watchlist_normalized(session):
    from app.core.normalize import normalize
    for w in await all_rows(session, m.SIUWatchlistEntry):
        assert w.normalized_value == normalize(w.entity_type, w.entity_value)


# ------------------------------------------------------------------------------ acquisition
async def test_acquisition_pipeline_states(session):
    subs = await all_rows(session, m.Submission)
    decisions = {d.submission_id: d for d in await all_rows(session, m.UnderwritingDecision)}
    quotes = await all_rows(session, m.Quote)
    policy_quote_ids = {p.quote_id for p in await all_rows(session, m.Policy) if p.quote_id}
    for s in subs:
        assert s.sla_due_at > s.received_at
        if s.status is SubmissionStatus.RECEIVED:
            assert s.id not in decisions, "RECEIVED submissions are left for Agent 9"
        if s.status in (SubmissionStatus.APPROVED, SubmissionStatus.QUOTED, SubmissionStatus.DECLINED, SubmissionStatus.REFERRED):
            assert s.id in decisions
    for q in quotes:
        assert q.premium_breakdown["total_premium"] == q.total_premium
        dec = decisions[q.submission_id]
        if q.status is QuoteStatus.BOUND and q.id in policy_quote_ids:
            assert dec.decision.value in ("APPROVE", "APPROVE_WITH_CONDITIONS")
    statuses = Counter(s.status for s in subs)
    assert statuses[SubmissionStatus.RECEIVED] >= 20
    leads = Counter(ld.status for ld in await all_rows(session, m.Lead))
    assert leads[LeadStatus.NEW] >= 60, "plenty of NEW leads for Agent 10"


async def test_uw_rated_premiums_match_quotes(session):
    """Pricing-engine determinism: premiums stored on the UW decision == premiums on the quotes built from it."""
    decisions = {d.id: d for d in await all_rows(session, m.UnderwritingDecision)}
    checked = 0
    for q in await all_rows(session, m.Quote):
        rated = decisions[q.uw_decision_id].approved_terms.get("rated_premiums", {})
        cov_deds = {c["code"]: c["deductible"] for c in q.coverages}
        product_deds = {c.code: c.deductibles.get(q.package_tier) for c in get_product(q.line_of_business).coverages}
        if all(cov_deds[k] == product_deds.get(k) for k in cov_deds):  # skip the deliberately altered mismatch quote
            assert rated[q.package_tier.value] == q.total_premium, q.quote_number
            checked += 1
    assert checked >= 50


# ------------------------------------------------------------------------------ demo scenarios
async def test_every_demo_scenario_is_present(manifest):
    assert set(manifest) == set(DEMO_SCENARIOS)


async def _one(session, model, col, value):
    return (await session.execute(select(model).where(col == value))).scalar_one()


async def test_demo_scenarios_have_expected_properties(session, manifest):
    S = manifest
    # Agent 10
    hot = await _one(session, m.Lead, m.Lead.lead_number, S["HOT_LEAD"]["lead_number"])
    assert hot.status is LeadStatus.NEW and hot.digital_signals["quote_completed"] and hot.state == "TX"
    inel = await _one(session, m.Lead, m.Lead.lead_number, S["INELIGIBLE_LEAD"]["lead_number"])
    assert inel.state not in rules.LICENSED_STATES
    bad = await _one(session, m.Lead, m.Lead.lead_number, S["INVALID_CONTACT_LEAD"]["lead_number"])
    assert "@" not in bad.email and len(bad.phone) < 10
    # Agent 9
    wild = await _one(session, m.Submission, m.Submission.submission_number, S["WILDFIRE_DECLINE_SUBMISSION"]["submission_number"])
    assert wild.risk_details["wildfire_score"] >= rules.HO_WILDFIRE_DECLINE and wild.status is SubmissionStatus.RECEIVED
    clean = await _one(session, m.Submission, m.Submission.submission_number, S["CLEAN_HOME_SUBMISSION"]["submission_number"])
    assert clean.risk_details["wildfire_score"] < rules.HO_WILDFIRE_REFER and clean.risk_details["roof_age_years"] <= 15
    refer = await _one(session, m.Submission, m.Submission.submission_number, S["REFER_AUTO_SUBMISSION"]["submission_number"])
    assert refer.risk_details["drivers"][0]["violations_3y"] > rules.PA_MAX_VIOLATIONS_3Y
    cannabis = await _one(session, m.Submission, m.Submission.submission_number, S["CANNABIS_BOP_SUBMISSION"]["submission_number"])
    assert cannabis.risk_details["business_class"] in rules.CL_OUT_OF_APPETITE_CLASSES
    # Agent 1
    for key in ("BOUND_QUOTE_READY", "BOUND_QUOTE_MISMATCH"):
        q = await _one(session, m.Quote, m.Quote.quote_number, S[key]["quote_number"])
        assert q.status is QuoteStatus.BOUND
        assert (await session.execute(select(m.Policy).where(m.Policy.quote_id == q.id))).scalar_one_or_none() is None
        dec = await session.get(m.UnderwritingDecision, q.uw_decision_id)
        coll = next(c for c in q.coverages if c["code"] == "COLL")["deductible"]
        below_min = coll < dec.approved_terms["min_deductibles"]["COLL"]
        assert below_min is (key == "BOUND_QUOTE_MISMATCH")
    # Agent 2
    hc = await _one(session, m.Policy, m.Policy.policy_number, S["HIGH_CHURN_RENEWAL"]["policy_number"])
    assert 80 <= (hc.expiration_date - AS_OF).days <= 95 and hc.renewal_premium / hc.total_premium >= 1.2
    lc = await _one(session, m.Policy, m.Policy.policy_number, S["LOW_CHURN_RENEWAL"]["policy_number"])
    assert lc.renewal_premium / lc.total_premium < 1.05 and any(d["code"] == "MULTI_POLICY" for d in lc.discounts)
    # Agent 4
    cust = await _one(session, m.Customer, m.Customer.customer_number, S["LIFE_EVENT_CROSS_SELL"]["customer_number"])
    assert {e["type"] for e in cust.life_events} == {"NEW_HOME", "NEW_CHILD"}
    lines = {p.line_of_business for p in (await session.execute(select(m.Policy).where(m.Policy.customer_id == cust.id))).scalars()}
    assert LineOfBusiness.HOMEOWNERS not in lines and LineOfBusiness.TERM_LIFE not in lines
    # Agent 5
    acct = await _one(session, m.BillingAccount, m.BillingAccount.account_number, S["BILLING_GRACE_PERIOD"]["billing_account_number"])
    assert acct.status is BillingStatus.GRACE_PERIOD and acct.grace_extensions_used_12m == 0 and acct.fee_waivers_used_12m == 0
    # Agent 6
    lapsed = await _one(session, m.Policy, m.Policy.policy_number, S["LAPSED_POLICY"]["policy_number"])
    assert lapsed.status is PolicyStatus.CANCELLED
    # Agents 7/8
    glass = await _one(session, m.Claim, m.Claim.claim_number, S["STP_GLASS_CLAIM"]["claim_number"])
    assert glass.status is ClaimStatus.REGISTERED and glass.estimated_loss_amount <= rules.STP_MAX_AMOUNT["GLASS"]
    ring = await _one(session, m.Claim, m.Claim.claim_number, S["FRAUD_RING_CLAIM"]["claim_number"])
    assert ring.status is ClaimStatus.REGISTERED and ring.attorney_represented
    watched = {w.normalized_value for w in await all_rows(session, m.SIUWatchlistEntry)}
    ring_providers = [await session.get(m.ServiceProvider, pid) for pid in ring.provider_ids]
    assert any(p.name.upper().replace("&", " ").split() and " ".join(p.name.upper().replace("&", " ").split()) in watched for p in ring_providers)
    related = S["FRAUD_RING_CLAIM"]["related_claims"].split(",")
    sharing = 0
    for num in related:
        other = await _one(session, m.Claim, m.Claim.claim_number, num)
        if any(pt.get("phone") == S["FRAUD_RING_CLAIM"]["shared_phone"] for pt in other.involved_parties):
            sharing += 1
        assert set(other.provider_ids) & set(ring.provider_ids)
    assert sharing >= 2
    early = await _one(session, m.Claim, m.Claim.claim_number, S["EARLY_LOSS_CLAIM"]["claim_number"])
    epol = await session.get(m.Policy, early.policy_id)
    assert (early.loss_date - epol.original_inception_date).days <= 30 and epol.endorsements
    nicb = await _one(session, m.Claim, m.Claim.claim_number, S["NICB_VIN_THEFT_CLAIM"]["claim_number"])
    assert nicb.vin in watched


# ------------------------------------------------------------------------------ determinism & idempotency
def _digest(rows) -> str:
    skip = {"created_at", "updated_at"}
    h = hashlib.sha256()
    for r in rows:
        data = {c.key: getattr(r, c.key) for c in r.__table__.columns if c.key not in skip}
        h.update(json.dumps([r.__tablename__, data], default=str, sort_keys=True).encode())
    return h.hexdigest()


def test_generator_is_deterministic():
    a = SeedGenerator(SEED, AS_OF).generate()
    b = SeedGenerator(SEED, AS_OF).generate()
    c = SeedGenerator(SEED + 1, AS_OF).generate()
    assert _digest(a.rows) == _digest(b.rows)
    assert a.manifest == b.manifest
    assert _digest(a.rows) != _digest(c.rows)


def test_generator_adapts_to_reference_date():
    later = SeedGenerator(SEED, date(2027, 6, 30)).generate()
    pols = [r for r in later.rows if isinstance(r, m.Policy) and r.status is PolicyStatus.ACTIVE]
    assert all(p.effective_date <= date(2027, 6, 30) < p.expiration_date for p in pols)


async def test_reseed_is_guarded_and_repeatable(seeded):
    with pytest.raises(AlreadySeededError):
        await seed_database(seed=SEED, as_of=AS_OF, reset=False)
    again = await seed_database(seed=SEED, as_of=AS_OF, reset=True)
    assert again["counts"] == seeded["counts"]
    assert again["demo_scenarios"] == seeded["demo_scenarios"]


# ------------------------------------------------------------------------------ knowledge base
async def test_knowledge_base_indexed_with_citations(session, seeded):
    docs = await all_rows(session, m.KBDocument)
    chunks = await all_rows(session, m.KBChunk)
    assert len(docs) == 13 and seeded["knowledge_base"]["chunks"] == len(chunks)
    assert len({c.citation for c in chunks}) == len(chunks)
    cats = {d.category.value for d in docs}
    # SPEC §5.2 (a)-(d)
    assert {"UNDERWRITING_GUIDELINES", "POLICY_WORDINGS", "SERVICING_RULES", "CLAIMS_FRAUD_RULES"} <= cats
    codes = {d.doc_code for d in docs}
    assert {"UW-PA", "UW-HO", "UW-CL", "PW-PA", "PW-HO", "SV-END", "SV-BIL", "CL-STP", "CL-SIU", "PC-CAT", "GOV-AUTH"} <= codes


async def test_knowledge_base_agrees_with_rule_constants(session):
    """Numeric thresholds in rules.py must appear in the cited KB section (prevents drift)."""
    by_cite = {f"{c.citation.split(' ')[0]} §{c.section_number}": f"{c.heading}\n{c.content}" for c in await all_rows(session, m.KBChunk)}
    expectations = {
        "GOV-AUTH §2.1": "0.80",
        "GOV-AUTH §2.3": "$25,000",
        "GOV-AUTH §3": "10%",
        "UW-HO §4.1": "80 or higher",
        "UW-HO §2.1": "$1,500,000",
        "UW-PA §3.4": "30 days",
        "UW-PA §4.1": "$150,000",
        "UW-CL §3.1": "$5,000,000",
        "SV-BIL §3.1": "10 days",
        "SV-BIL §4.1": "$15",
        "SV-BIL §4.2": "$25",
        "CL-STP §2.1": "$1,500",
        "CL-SIU §2.1": "+20",
        "PC-CAT §3.1": "12%",
        "PC-CAT §5.2": "10%",
    }
    for cite, needle in expectations.items():
        assert needle in by_cite[cite], f"{cite} should mention {needle}"
    assert rules.HITL_CONFIDENCE_THRESHOLD == 0.80 and rules.HITL_HIGH_IMPACT_CLAIM_PAYMENT == 25_000
    assert rules.HO_WILDFIRE_DECLINE == 80 and rules.PA_MAX_LAPSE_DAYS_AUTO_APPROVE == 30
    assert rules.LATE_FEE == 15 and rules.NSF_FEE == 25 and rules.STP_MAX_AMOUNT["GLASS"] == 1500
    assert rules.DISCOUNTS["MULTI_POLICY"] == 0.12 and rules.RETENTION_DISCRETIONARY_CREDIT_AUTHORITY == 0.10
    assert rules.FRAUD_INDICATOR_WEIGHTS["LOSS_SOON_AFTER_INCEPTION"] == 20
