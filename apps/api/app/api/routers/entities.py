"""REST CRUD endpoints for the Core Insurance Mock Engine entities (Policy Admin, Billing, Claims, CRM, SIU)."""
from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.api.crud import crud_router
from app.core.catalog import get_product
from app.core.normalize import normalize
from app.core.numbering import next_number
from app.core.sla import submission_sla_due
from app.models.base import new_id, utcnow
from app.schemas.enums import EventType
from app.schemas import core as s


async def _require(session: AsyncSession, model, item_id: str | None, label: str):
    if item_id is None:
        return None
    obj = await session.get(model, item_id)
    if obj is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{label} {item_id} does not exist")
    return obj


# ---------------------------------------------------------------- before_create hooks (server-assigned fields)
async def _customer(session, d: dict[str, Any]):
    d["customer_number"] = await next_number(session, "customer")
    d["customer_since"] = d.get("customer_since") or date.today()
    return d


async def _staff(session, d):
    d["employee_number"] = await next_number(session, "employee")
    return d


async def _lead(session, d):
    await _require(session, m.Customer, d.get("customer_id"), "customer")
    await _require(session, m.StaffMember, d.get("assigned_rep_id"), "staff member")
    d["lead_number"] = await next_number(session, "lead")
    d["captured_at"] = d.get("captured_at") or utcnow()
    return d


async def _submission(session, d):
    await _require(session, m.Customer, d["customer_id"], "customer")
    await _require(session, m.Lead, d.get("lead_id"), "lead")
    now = utcnow()
    d["submission_number"] = await next_number(session, "submission", on=now.date())
    d["received_at"] = now
    d["sla_due_at"] = submission_sla_due(now, d["line_of_business"])
    return d


# ---------------------------------------------------------------- after_create hooks (start the agent pipeline)
async def _lead_captured(session, lead) -> list[str]:
    from app.agents.runtime.events import bus

    trace = await bus.trace_for(session, lead.customer_id)
    ev = await bus.emit(session, EventType.LEAD_CAPTURED, source="api:leads", trace_id=trace or new_id(),
                        entity_type="lead", entity_id=lead.id,
                        payload={"lead_number": lead.lead_number, "product_interest": str(lead.product_interest)})
    return [ev.id]


async def _submission_received(session, sub) -> list[str]:
    from app.agents.runtime.events import bus

    trace = await bus.trace_for(session, sub.lead_id)
    ev = await bus.emit(session, EventType.SUBMISSION_RECEIVED, source="api:submissions", trace_id=trace or new_id(),
                        entity_type="submission", entity_id=sub.id,
                        payload={"submission_number": sub.submission_number,
                                 "line_of_business": str(sub.line_of_business), "lead_id": sub.lead_id})
    return [ev.id]


async def _uw_decision(session, d):
    await _require(session, m.Submission, d["submission_id"], "submission")
    d["decided_at"] = utcnow()
    return d


async def _quote(session, d):
    await _require(session, m.Customer, d["customer_id"], "customer")
    await _require(session, m.Submission, d.get("submission_id"), "submission")
    await _require(session, m.UnderwritingDecision, d.get("uw_decision_id"), "underwriting decision")
    d["quote_number"] = await next_number(session, "quote")
    return d


async def _policy(session, d):
    await _require(session, m.Customer, d["customer_id"], "customer")
    await _require(session, m.Quote, d.get("quote_id"), "quote")
    d["product_code"] = get_product(d["line_of_business"]).product_code
    d["original_inception_date"] = d.get("original_inception_date") or d["effective_date"]
    d["policy_number"] = await next_number(session, "policy", lob=d["line_of_business"], state=d["state"])
    return d


async def _claim(session, d):
    policy = await _require(session, m.Policy, d["policy_id"], "policy")
    d["customer_id"] = policy.customer_id
    d["line_of_business"] = policy.line_of_business
    d["reported_at"] = utcnow()
    d["claim_number"] = await next_number(session, "claim")
    return d


async def _watchlist(session, d):
    d["normalized_value"] = normalize(d["entity_type"], d["entity_value"])
    d["listed_on"] = d.get("listed_on") or date.today()
    return d


async def _watchlist_update(session, obj, d):
    if "entity_value" in d or "entity_type" in d:
        d["normalized_value"] = normalize(d.get("entity_type") or obj.entity_type, d.get("entity_value") or obj.entity_value)
    return d


async def _interaction(session, d):
    await _require(session, m.Customer, d.get("customer_id"), "customer")
    await _require(session, m.Lead, d.get("lead_id"), "lead")
    d["occurred_at"] = d.get("occurred_at") or utcnow()
    return d


async def _service_case(session, d):
    await _require(session, m.Customer, d["customer_id"], "customer")
    d["case_number"] = await next_number(session, "service_case")
    d["opened_at"] = utcnow()
    return d


async def _siu_case_update(session, obj, d):
    if d.get("status") == "CLOSED" and obj.closed_at is None:
        d["closed_at"] = utcnow()
    return d


# ---------------------------------------------------------------- router assembly
router = APIRouter()
_routers = [
    # CRM / parties
    crud_router(model=m.Customer, read=s.CustomerRead, create=s.CustomerCreate, update=s.CustomerUpdate,
                prefix="/customers", tag="Customers", lookup_field="customer_number",
                filters=("state", "customer_type", "credit_tier", "homeowner", "zip_code"),
                search_fields=("first_name", "last_name", "business_name", "email", "customer_number"),
                before_create=_customer, allow_delete=True),
    crud_router(model=m.StaffMember, read=s.StaffRead, create=s.StaffCreate, update=s.StaffUpdate,
                prefix="/staff", tag="Staff", filters=("role", "territory", "active"), search_fields=("full_name",),
                before_create=_staff),
    crud_router(model=m.ServiceProvider, read=s.ServiceProviderRead, create=s.ServiceProviderCreate,
                update=s.ServiceProviderUpdate, prefix="/service-providers", tag="Service Providers",
                filters=("provider_type", "state", "preferred_network"), search_fields=("name", "phone", "tax_id")),
    # Catalog & market (read-only reference data)
    crud_router(model=m.Product, read=s.ProductRead, prefix="/products", tag="Products",
                filters=("line_of_business", "is_commercial"), lookup_field="product_code", order_by="product_code"),
    crud_router(model=m.CompetitorBenchmark, read=s.CompetitorBenchmarkRead, prefix="/competitor-benchmarks",
                tag="Competitor Benchmarks", filters=("line_of_business", "state", "risk_tier", "carrier_name")),
    # Acquisition
    crud_router(model=m.Lead, read=s.LeadRead, create=s.LeadCreate, update=s.LeadUpdate, prefix="/leads", tag="Leads",
                filters=("status", "lead_tier", "source", "product_interest", "state", "assigned_rep_id", "customer_id"),
                search_fields=("first_name", "last_name", "email", "lead_number"), before_create=_lead,
                after_create=_lead_captured,
                lookup_field="lead_number", order_by="captured_at"),
    crud_router(model=m.Submission, read=s.SubmissionRead, create=s.SubmissionCreate, update=s.SubmissionUpdate,
                prefix="/submissions", tag="Submissions",
                filters=("status", "line_of_business", "state", "channel", "priority", "customer_id", "assigned_underwriter_id"),
                search_fields=("submission_number", "broker_name"), before_create=_submission,
                after_create=_submission_received,
                lookup_field="submission_number", order_by="received_at"),
    crud_router(model=m.UnderwritingDecision, read=s.UWDecisionRead, create=s.UWDecisionCreate, update=s.UWDecisionUpdate,
                prefix="/uw-decisions", tag="Underwriting Decisions",
                filters=("submission_id", "decision", "appetite_fit", "risk_tier", "is_final"), before_create=_uw_decision,
                order_by="decided_at"),
    crud_router(model=m.Quote, read=s.QuoteRead, create=s.QuoteCreate, update=s.QuoteUpdate, prefix="/quotes", tag="Quotes",
                filters=("status", "line_of_business", "package_tier", "customer_id", "submission_id", "state"),
                search_fields=("quote_number",), before_create=_quote, lookup_field="quote_number"),
    # Policy admin & billing
    crud_router(model=m.Policy, read=s.PolicyRead, create=s.PolicyCreate, update=s.PolicyUpdate, prefix="/policies",
                tag="Policies", filters=("status", "line_of_business", "state", "customer_id", "risk_tier", "payment_plan"),
                search_fields=("policy_number",), before_create=_policy, lookup_field="policy_number",
                order_by="effective_date"),
    crud_router(model=m.BillingAccount, read=s.BillingAccountRead, update=s.BillingAccountUpdate,
                prefix="/billing-accounts", tag="Billing", filters=("status", "customer_id", "policy_id", "payment_plan", "autopay_enabled"),
                lookup_field="account_number"),
    crud_router(model=m.BillingInstallment, read=s.InstallmentRead, prefix="/billing-installments", tag="Billing",
                filters=("billing_account_id", "status"), order_by="due_date"),
    crud_router(model=m.BillingTransaction, read=s.TransactionRead, prefix="/billing-transactions", tag="Billing",
                filters=("billing_account_id", "transaction_type"), order_by="posted_at"),
    crud_router(model=m.RenewalOutcome, read=s.RenewalOutcomeRead, prefix="/renewal-outcomes", tag="Renewals",
                filters=("outcome", "policy_id", "customer_id"), order_by="term_end_date"),
    # Claims & SIU
    crud_router(model=m.Claim, read=s.ClaimRead, create=s.ClaimCreate, update=s.ClaimUpdate, prefix="/claims", tag="Claims",
                filters=("status", "loss_cause", "line_of_business", "policy_id", "customer_id", "complexity_tier",
                         "severity_level", "fraud_risk_classification", "stp_eligible", "payment_hold", "assigned_adjuster_id"),
                search_fields=("claim_number", "loss_description"), before_create=_claim, lookup_field="claim_number",
                order_by="reported_at"),
    crud_router(model=m.SIUWatchlistEntry, read=s.WatchlistRead, create=s.WatchlistCreate, update=s.WatchlistUpdate,
                prefix="/siu/watchlist", tag="SIU", filters=("entity_type", "source", "risk_level", "active"),
                search_fields=("entity_value", "reason"), before_create=_watchlist, before_update=_watchlist_update,
                allow_delete=True, order_by="listed_on"),
    crud_router(model=m.FraudAlert, read=s.FraudAlertRead, prefix="/siu/fraud-alerts", tag="SIU",
                filters=("claim_id", "classification", "status")),
    crud_router(model=m.SIUCase, read=s.SIUCaseRead, update=s.SIUCaseUpdate, prefix="/siu/cases", tag="SIU",
                filters=("status", "disposition", "claim_id", "investigator_id"), before_update=_siu_case_update,
                lookup_field="case_number", order_by="opened_at"),
    # CRM & servicing
    crud_router(model=m.CRMInteraction, read=s.InteractionRead, create=s.InteractionCreate, update=s.InteractionUpdate,
                prefix="/crm/interactions", tag="CRM",
                filters=("customer_id", "lead_id", "policy_id", "claim_id", "channel", "interaction_type", "intent", "direction"),
                search_fields=("subject", "content"), before_create=_interaction, order_by="occurred_at"),
    crud_router(model=m.ServiceCase, read=s.ServiceCaseRead, create=s.ServiceCaseCreate, update=s.ServiceCaseUpdate,
                prefix="/service-cases", tag="Service Cases",
                filters=("customer_id", "policy_id", "status", "intent", "priority", "channel"),
                search_fields=("summary", "case_number"), before_create=_service_case, lookup_field="case_number",
                order_by="opened_at"),
    crud_router(model=m.Notification, read=s.NotificationRead, prefix="/notifications", tag="CRM",
                filters=("customer_id", "policy_id", "claim_id", "channel", "template", "status")),
    # Governance ledger (read-only; written by the Phase 2 agent runtime)
    crud_router(model=m.PlatformEvent, read=s.PlatformEventRead, prefix="/events", tag="Governance",
                filters=("event_type", "trace_id", "source", "entity_id", "status"), order_by="emitted_at"),
    crud_router(model=m.AgentRun, read=s.AgentRunRead, prefix="/agent-runs", tag="Governance",
                filters=("agent_id", "trace_id", "status", "entity_id"), order_by="started_at"),
    crud_router(model=m.AgentAuditLog, read=s.AuditLogRead, prefix="/audit-logs", tag="Governance",
                filters=("trace_id", "agent_id", "run_id", "action"), order_by="sequence_no"),
    crud_router(model=m.HITLTask, read=s.HITLTaskRead, prefix="/hitl-tasks", tag="Governance",
                filters=("status", "agent_id", "assigned_role", "priority", "entity_id", "trace_id"),
                lookup_field="task_number"),
]
for r in _routers:
    router.include_router(r)
