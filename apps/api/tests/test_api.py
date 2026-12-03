"""REST CRUD + core-engine endpoint tests against the seeded database."""
from __future__ import annotations

from datetime import date, timedelta

API = "/api/v1"


async def test_health_and_stats(client, seeded):
    assert (await client.get("/health")).json() == {"status": "ok"}
    stats = (await client.get(f"{API}/system/stats")).json()
    assert stats["customers"] == seeded["counts"]["customers"]
    cfg = (await client.get(f"{API}/system/config")).json()
    assert cfg["llm_mode"] in ("MOCK", "LIVE")


async def test_list_pagination_filters_and_search(client):
    page = (await client.get(f"{API}/customers", params={"limit": 10, "offset": 5})).json()
    assert len(page["items"]) == 10 and page["total"] > 300 and page["offset"] == 5
    tx = (await client.get(f"{API}/customers", params={"state": "TX", "limit": 500})).json()
    assert tx["total"] > 0 and all(c["state"] == "TX" for c in tx["items"])
    hold = (await client.get(f"{API}/claims", params={"payment_hold": "true"})).json()
    assert all(c["payment_hold"] for c in hold["items"])
    found = (await client.get(f"{API}/leads", params={"q": "raman"})).json()
    assert any(ld["last_name"] == "Raman" for ld in found["items"])
    bad = await client.get(f"{API}/policies", params={"status": "NOT_A_STATUS"})
    assert bad.status_code == 422


async def test_customer_crud_lifecycle(client):
    payload = {"first_name": "Test", "last_name": "Person", "email": "test.person@example.com", "phone": "5125550100",
               "address_line1": "1 Test Ln", "city": "Austin", "state": "TX", "zip_code": "78701", "credit_tier": "GOOD"}
    r = await client.post(f"{API}/customers", json=payload)
    assert r.status_code == 201, r.text
    cust = r.json()
    assert cust["customer_number"].startswith("CUST-") and cust["display_name"] == "Test Person"
    r = await client.patch(f"{API}/customers/{cust['id']}", json={"city": "Round Rock", "zip_code": "78664"})
    assert r.status_code == 200 and r.json()["city"] == "Round Rock"
    assert (await client.get(f"{API}/customers/by-customer-number/{cust['customer_number']}")).json()["id"] == cust["id"]
    assert (await client.delete(f"{API}/customers/{cust['id']}")).status_code == 204
    assert (await client.get(f"{API}/customers/{cust['id']}")).status_code == 404


async def test_customer_validation_errors(client):
    base = {"email": "x@example.com", "phone": "5125550100", "address_line1": "1 A St", "city": "Austin", "zip_code": "78701"}
    assert (await client.post(f"{API}/customers", json={**base, "first_name": "A", "last_name": "B", "state": "Texas"})).status_code == 422
    assert (await client.post(f"{API}/customers", json={**base, "customer_type": "BUSINESS", "state": "TX"})).status_code == 422
    assert (await client.post(f"{API}/customers", json={**base, "first_name": "A", "last_name": "B", "state": "TX", "hacker": 1})).status_code == 422
    assert (await client.patch(f"{API}/customers/does-not-exist", json={"city": "X"})).status_code == 404


async def test_delete_with_dependents_is_rejected(client, manifest):
    cust = (await client.get(f"{API}/customers/by-customer-number/{manifest['HIGH_CHURN_RENEWAL']['customer_number']}")).json()
    r = await client.delete(f"{API}/customers/{cust['id']}")
    assert r.status_code == 409


async def test_lookup_by_business_numbers(client, manifest):
    pol = await client.get(f"{API}/policies/by-policy-number/{manifest['HIGH_CHURN_RENEWAL']['policy_number']}")
    assert pol.status_code == 200 and pol.json()["line_of_business"] == "PERSONAL_AUTO"
    claim = await client.get(f"{API}/claims/by-claim-number/{manifest['STP_GLASS_CLAIM']['claim_number']}")
    assert claim.json()["loss_cause"] == "GLASS"
    quote = await client.get(f"{API}/quotes/by-quote-number/{manifest['BOUND_QUOTE_READY']['quote_number']}")
    assert quote.json()["status"] == "BOUND"
    assert (await client.get(f"{API}/policies/by-policy-number/PA-TX-9999999")).status_code == 404


async def test_customer_360(client, manifest):
    cust = (await client.get(f"{API}/customers/by-customer-number/{manifest['HIGH_CHURN_RENEWAL']['customer_number']}")).json()
    view = (await client.get(f"{API}/customers/{cust['id']}/360")).json()
    assert view["customer"]["id"] == cust["id"]
    assert len(view["policies"]) == 1 and len(view["billing_accounts"]) == 1 and len(view["claims"]) == 1
    assert any(i["interaction_type"] == "COMPLAINT" for i in view["recent_interactions"])


async def test_billing_ledger(client, manifest):
    acct = (await client.get(f"{API}/billing-accounts/by-account-number/{manifest['BILLING_GRACE_PERIOD']['billing_account_number']}")).json()
    ledger = (await client.get(f"{API}/billing-accounts/{acct['id']}/ledger")).json()
    assert ledger["account"]["status"] == "GRACE_PERIOD"
    assert len(ledger["installments"]) == 12 and any(i["status"] == "PAST_DUE" for i in ledger["installments"])
    assert round(sum(t["amount"] for t in ledger["transactions"]), 2) == ledger["account"]["balance_due"]


async def test_create_claim_derives_policy_fields(client, manifest):
    pol = (await client.get(f"{API}/policies/by-policy-number/{manifest['LOW_CHURN_RENEWAL']['policy_number']}")).json()
    body = {"policy_id": pol["id"], "loss_date": (date.today() - timedelta(days=1)).isoformat(), "report_channel": "PORTAL",
            "loss_cause": "GLASS", "loss_description": "Windshield cracked by a rock on the freeway.", "estimated_loss_amount": 450}
    r = await client.post(f"{API}/claims", json=body)
    assert r.status_code == 201, r.text
    claim = r.json()
    assert claim["claim_number"].startswith("CLM-") and claim["customer_id"] == pol["customer_id"]
    assert claim["line_of_business"] == "PERSONAL_AUTO" and claim["status"] == "REGISTERED"
    r = await client.post(f"{API}/claims", json={**body, "policy_id": "nope"})
    assert r.status_code == 422


async def test_create_submission_validates_risk_contract(client, manifest):
    cust = (await client.get(f"{API}/customers/by-customer-number/{manifest['LIFE_EVENT_CROSS_SELL']['customer_number']}")).json()
    good_risk = {"property_address": "12 Oak Ct, Raleigh, NC 27615", "year_built": 2004, "construction": "FRAME", "square_feet": 2300,
                 "roof_type": "ASPHALT_SHINGLE", "roof_age_years": 6, "protection_class": 3, "coverage_a_dwelling": 465000,
                 "distance_to_coast_miles": 120, "wildfire_score": 8}
    body = {"customer_id": cust["id"], "line_of_business": "HOMEOWNERS", "state": "NC", "risk_details": good_risk,
            "requested_effective_date": (date.today() + timedelta(days=14)).isoformat()}
    r = await client.post(f"{API}/submissions", json=body)
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["submission_number"].startswith("SUB-") and sub["sla_due_at"] > sub["received_at"]
    assert sub["risk_details"]["lob"] == "HOMEOWNERS"  # normalized through the contract
    bad = {**body, "risk_details": {**good_risk, "roof_type": "THATCH"}}
    assert (await client.post(f"{API}/submissions", json=bad)).status_code == 422


async def test_watchlist_screening_normalizes_inputs(client, manifest):
    ring_phone = manifest["FRAUD_RING_CLAIM"]["shared_phone"]
    providers = (await client.get(f"{API}/service-providers", params={"q": "Metro Spine"})).json()["items"]
    clinic_phone = providers[0]["phone"]
    pretty = f"({clinic_phone[:3]}) {clinic_phone[3:6]}-{clinic_phone[6:]}"
    hit = (await client.get(f"{API}/siu/watchlist-screen", params={"entity_type": "PHONE", "value": pretty})).json()
    assert hit["normalized"] == clinic_phone and len(hit["matches"]) == 1
    name_hit = (await client.get(f"{API}/siu/watchlist-screen", params={"entity_type": "PROVIDER", "value": "metro spine & rehab center"})).json()
    assert len(name_hit["matches"]) == 1
    miss = (await client.get(f"{API}/siu/watchlist-screen", params={"entity_type": "PHONE", "value": ring_phone})).json()
    assert miss["matches"] == []


async def test_watchlist_crud(client):
    r = await client.post(f"{API}/siu/watchlist", json={"entity_type": "PHONE", "entity_value": "+1 (999) 555-0142",
                                                       "reason": "Test entry", "risk_level": "MEDIUM"})
    assert r.status_code == 201 and r.json()["normalized_value"] == "9995550142"
    r2 = await client.patch(f"{API}/siu/watchlist/{r.json()['id']}", json={"entity_value": "999-555-0143"})
    assert r2.json()["normalized_value"] == "9995550143"
    assert (await client.delete(f"{API}/siu/watchlist/{r.json()['id']}")).status_code == 204


async def test_siu_case_closing_sets_timestamp(client):
    open_cases = (await client.get(f"{API}/siu/cases", params={"status": "INVESTIGATING"})).json()["items"]
    assert open_cases
    r = await client.patch(f"{API}/siu/cases/{open_cases[0]['id']}", json={"status": "CLOSED", "disposition": "FALSE_POSITIVE"})
    assert r.status_code == 200 and r.json()["closed_at"] is not None


AUTO_RISK = {"garaging_zip": "78701", "drivers": [{"name": "A B", "age": 35, "years_licensed": 17}],
             "vehicles": [{"vin": "1HGCM82633A004352", "year": 2022, "make": "Honda", "model": "Civic", "value": 22000, "annual_mileage": 11000}]}


async def test_pricing_engine_endpoints(client):
    req = {"line_of_business": "PERSONAL_AUTO", "state": "TX", "zip_code": "78701", "risk_details": AUTO_RISK}
    one = (await client.post(f"{API}/core/pricing/rate", json=req)).json()
    again = (await client.post(f"{API}/core/pricing/rate", json=req)).json()
    assert one == again and one["package_tier"] == "RECOMMENDED" and one["total_premium"] > 0
    pkgs = (await client.post(f"{API}/core/pricing/packages", json=req)).json()
    totals = [p["total_premium"] for p in pkgs]
    assert [p["package_tier"] for p in pkgs] == ["BASIC", "RECOMMENDED", "PREMIER"] and totals == sorted(totals)
    bad = {**req, "risk_details": {**AUTO_RISK, "vehicles": [{**AUTO_RISK["vehicles"][0], "vin": "SHORT"}]}}
    assert (await client.post(f"{API}/core/pricing/rate", json=bad)).status_code == 422


async def test_knowledge_endpoints(client):
    docs = (await client.get(f"{API}/knowledge/documents")).json()
    assert len(docs) == 13
    uw = (await client.get(f"{API}/knowledge/documents", params={"category": "UNDERWRITING_GUIDELINES"})).json()
    assert {d["doc_code"] for d in uw} == {"UW-GEN", "UW-PA", "UW-HO", "UW-CL"}
    detail = (await client.get(f"{API}/knowledge/documents/CL-SIU")).json()
    assert detail["chunks"][0]["citation"].startswith("CL-SIU §")
    hits = (await client.get(f"{API}/knowledge/search", params={"q": "wildfire score decline", "category": "UNDERWRITING_GUIDELINES"})).json()
    assert hits and hits[0]["citation"].startswith("UW-HO §4.1")
    hits = (await client.get(f"{API}/knowledge/search", params={"q": "grace period extension"})).json()
    assert hits[0]["doc_code"] == "SV-BIL"
    assert (await client.get(f"{API}/knowledge/documents/NOPE")).status_code == 404


async def test_openapi_documents_filters(client):
    spec = (await client.get("/openapi.json")).json()
    params = {p["name"] for p in spec["paths"]["/api/v1/claims"]["get"]["parameters"]}
    assert {"status", "fraud_risk_classification", "limit", "offset", "q"} <= params
