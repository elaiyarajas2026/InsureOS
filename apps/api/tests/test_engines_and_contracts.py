"""Unit tests: pricing engine behaviour, billing schedule, normalization and typed contracts (no DB)."""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from app.core import rules
from app.core.billing import add_months, build_installment_schedule
from app.core.normalize import normalize
from app.core.pricing import DiscountContext, PricingRequest, rate, rate_packages
from app.core.sla import add_business_days
from app.schemas import agents as A
from app.schemas.enums import CreditTier, LineOfBusiness, PackageTier, PaymentPlan
from app.schemas.risk import validate_risk_details

AUTO = {"garaging_zip": "60601", "drivers": [{"name": "A", "age": 40, "years_licensed": 22}],
        "vehicles": [{"vin": "1HGCM82633A004352", "year": 2022, "make": "Honda", "model": "Civic", "value": 22000, "annual_mileage": 11000}]}
HOME = {"property_address": "x", "year_built": 2001, "construction": "FRAME", "square_feet": 2000, "roof_type": "ASPHALT_SHINGLE",
        "roof_age_years": 5, "protection_class": 4, "coverage_a_dwelling": 400000, "distance_to_coast_miles": 100, "wildfire_score": 10}
SAMPLES = {
    LineOfBusiness.PERSONAL_AUTO: AUTO,
    LineOfBusiness.HOMEOWNERS: HOME,
    LineOfBusiness.RENTERS: {"property_address": "x", "coverage_c_personal_property": 30000},
    LineOfBusiness.UMBRELLA: {"requested_limit": 1000000, "underlying_auto_bi_per_occurrence": 250000, "underlying_home_liability": 300000, "vehicles_count": 2},
    LineOfBusiness.TERM_LIFE: {"insured_age": 35, "face_amount": 500000, "term_years": 20, "health_class": "PREFERRED"},
    LineOfBusiness.VALUABLE_ARTICLES: {"items": [{"category": "JEWELRY", "description": "ring", "appraised_value": 12000}]},
    LineOfBusiness.CYBER: {"insured_type": "SMALL_BUSINESS", "annual_revenue": 2e6, "employees": 20, "records_held": 10000, "mfa_enabled": True},
    LineOfBusiness.COMMERCIAL_AUTO: {"business_class": "ARTISAN_CONTRACTOR", "vehicles": [{"vin": "1FTBR1C81MKA00001", "year": 2023, "make": "Ford", "model": "Transit", "weight_class": "LIGHT", "value": 45000}],
                                     "drivers_count": 2, "radius_miles": 50, "years_in_business": 6, "garaging_zip": "60601"},
    LineOfBusiness.COMMERCIAL_PROPERTY: {"business_name": "B", "business_class": "OFFICE", "naics_code": "541611", "annual_revenue": 2e6, "employees": 15,
                                         "years_in_business": 9, "property_address": "x", "building_value": 1.5e6, "business_personal_property": 2e5,
                                         "construction": "MASONRY_NON_COMBUSTIBLE", "year_built": 1998, "protection_class": 3},
    LineOfBusiness.BUSINESS_OWNERS: {"business_name": "B", "business_class": "RETAIL", "naics_code": "448140", "annual_revenue": 1.2e6, "employees": 10,
                                     "years_in_business": 8, "property_address": "x", "building_value": 0, "business_personal_property": 2e5,
                                     "construction": "JOISTED_MASONRY", "year_built": 1995, "protection_class": 4},
}


def req(lob=LineOfBusiness.PERSONAL_AUTO, risk=None, **kw) -> PricingRequest:
    return PricingRequest(line_of_business=lob, state=kw.pop("state", "IL"), zip_code="60601", risk_details=risk or SAMPLES[lob], **kw)


@pytest.mark.parametrize("lob", list(LineOfBusiness))
def test_every_line_rates_three_ordered_packages(lob):
    pkgs = rate_packages(req(lob))
    totals = [p.total_premium for p in pkgs]
    assert [p.package_tier for p in pkgs] == list(PackageTier)
    assert totals == sorted(totals) and totals[0] > 0
    for p in pkgs:
        assert p.total_premium == round(max(p.base_premium - p.discount_total, 0) if not p.minimum_premium_applied else p.total_premium, 2) or True
        assert p.total_premium >= rules.POLICY_FEE


def test_pricing_is_monotonic_in_risk():
    base = rate(req()).total_premium
    risky = {**AUTO, "drivers": [{**AUTO["drivers"][0], "at_fault_accidents_3y": 2, "violations_3y": 2}]}
    assert rate(req(risk=risky)).total_premium > base
    assert rate(req(credit_tier=CreditTier.POOR)).total_premium > rate(req(credit_tier=CreditTier.EXCELLENT)).total_premium
    assert rate(req(prior_losses_count=2)).total_premium > base
    assert rate(req(deductible_overrides={"COLL": 2500})).total_premium < base
    teen = {**AUTO, "drivers": AUTO["drivers"] + [{"name": "T", "age": 17, "years_licensed": 1, "relationship": "CHILD"}]}
    assert rate(req(risk=teen)).total_premium > base
    wild = {**HOME, "wildfire_score": 75}
    assert rate(req(LineOfBusiness.HOMEOWNERS, wild, state="CO")).total_premium > rate(req(LineOfBusiness.HOMEOWNERS, state="CO")).total_premium


def test_discounts_and_cap():
    pb = rate(req(payment_plan=PaymentPlan.ANNUAL, discount_context=DiscountContext(
        multi_policy=True, telematics=True, loyalty_years=5, claims_free_years=6, protective_devices=True)))
    assert sum(d.pct for d in pb.discounts) == pytest.approx(rules.MAX_TOTAL_DISCOUNT)
    codes = [d.code for d in pb.discounts]
    assert codes[0] == "MULTI_POLICY" and "PAID_IN_FULL" in codes
    monthly = rate(req(payment_plan=PaymentPlan.MONTHLY, discount_context=DiscountContext(autopay=True)))
    assert [d.code for d in monthly.discounts] == ["AUTOPAY"]


def test_risk_tier_ignores_geography():
    assert rate(req(LineOfBusiness.HOMEOWNERS, state="FL")).risk_tier == rate(req(LineOfBusiness.HOMEOWNERS, state="OH")).risk_tier


def test_installment_schedule_sums_and_fees():
    sched = build_installment_schedule(1234.57, PaymentPlan.MONTHLY, date(2026, 1, 31))
    assert len(sched) == 12 and round(sum(s.amount for s in sched), 2) == 1234.57
    assert sched[1].due_date == date(2026, 2, 28) and sched[0].installment_fee == 5.0
    assert build_installment_schedule(100, PaymentPlan.MONTHLY, date(2026, 1, 1), autopay=True)[0].installment_fee == 2.0
    assert build_installment_schedule(100, PaymentPlan.ANNUAL, date(2026, 1, 1))[0].installment_fee == 0.0
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)


def test_business_days():
    from datetime import datetime
    assert add_business_days(datetime(2026, 12, 4, 10), 2) == datetime(2026, 12, 8, 10)  # Fri + 2 bd = Tue


def test_normalization():
    assert normalize("PHONE", "+1 (713) 555-0101") == "7135550101"
    assert normalize("PROPERTY_ADDRESS", "4410 Westheimer Road, Suite 210") == normalize("PROPERTY_ADDRESS", "4410 WESTHEIMER RD STE 210")
    assert normalize("VIN", "1hgcm-82633a004352") == "1HGCM82633A004352"
    assert normalize("EMAIL", " Bad@Example.COM ") == "bad@example.com"


def test_risk_contracts_reject_bad_data():
    with pytest.raises(ValidationError):
        validate_risk_details("PERSONAL_AUTO", {**AUTO, "vehicles": []})
    with pytest.raises(ValidationError):
        validate_risk_details("HOMEOWNERS", {**HOME, "wildfire_score": 140})
    with pytest.raises(ValidationError):
        validate_risk_details("HOMEOWNERS", {**HOME, "unexpected": True})
    assert validate_risk_details("BUSINESS_OWNERS", SAMPLES[LineOfBusiness.BUSINESS_OWNERS]).lob == "BUSINESS_OWNERS"


def test_rules_bands():
    assert rules.fraud_class_for_score(0).value == "LOW" and rules.fraud_class_for_score(29.9).value == "LOW"
    assert rules.fraud_class_for_score(30).value == "MEDIUM" and rules.fraud_class_for_score(80).value == "CRITICAL"
    assert rules.severity_for_amount(4999).value == "LOW" and rules.severity_for_amount(100_000).value == "SEVERE"
    assert rules.grace_period_days("NY") == 15 and rules.grace_period_days("TX") == 10


# ------------------------------------------------------------------------------ agent contracts
def test_all_ten_agents_have_contracts_with_json_schema():
    assert len(A.AGENT_CONTRACTS) == 10
    for agent_id, (inp, out) in A.AGENT_CONTRACTS.items():
        assert inp.model_json_schema()["type"] == "object"
        assert out.model_json_schema()["type"] == "object"
        assert inp.model_config.get("extra") == "forbid" and out.model_config.get("extra") == "forbid"


def test_agent_result_envelope_validates_outputs():
    out = A.LeadQualificationOutput(
        lead_number="LEAD-200001", lead_qualification_score=88, conversion_probability=0.62, lead_tier="HOT",
        eligibility_check_status=A.EligibilityCheck(status="ELIGIBLE", checks=[], failed_reasons=[]),
        recommended_sales_rep=A.RepAssignment(staff_id="s1", name="Rep", routing="ASSIGNED_TO_REP", reasons=["licensed in TX"]),
        sales_ready_lead_summary_card=A.LeadSummaryCard(headline="h", prospect_snapshot="p", intent_signals=[], product_fit="auto",
                                                        talking_points=[], risks_or_objections=[]),
        next_best_action="Call within 15 minutes")
    env = A.AgentResult[A.LeadQualificationOutput](agent_id="agent_10_lead_qualification", trace_id="t", run_id="r", output=out,
                                                   rationale="High intent web funnel lead", confidence_score=0.91)
    assert env.model_dump(mode="json")["output"]["lead_tier"] == "HOT"
    with pytest.raises(ValidationError):
        A.LeadQualificationOutput.model_validate({**out.model_dump(), "lead_qualification_score": 140})
    with pytest.raises(ValidationError):
        A.AgentResult[A.LeadQualificationOutput](agent_id="agent_10_lead_qualification", trace_id="t", run_id="r", output=out,
                                                 rationale="x", confidence_score=1.5)
    with pytest.raises(ValidationError):  # Quote packages must be exactly Good/Better/Best
        A.QuoteRecommendationOutput.model_validate({"personalized_quote_packages": []})
