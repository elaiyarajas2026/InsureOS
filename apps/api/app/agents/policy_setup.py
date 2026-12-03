"""Agent 1 - Policy Setup (SPEC §4.1).

Trigger: QUOTE_BOUND. Validates the bound terms against the underwriter's approved terms; when they match it
issues the policy (number, documents, billing schedule with down payment, welcome package) and emits
POLICY_ISSUED. Any mismatch is escalated to UW Operations with the field-level differences and the cited rule -
nothing is issued until a reviewer approves (GOV-AUTH §2.1). A re-delivered event for an issued quote is a no-op.
"""
from __future__ import annotations

from typing import Any

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, Escalation, EventSpec, ProposedAction, RunContext
from app.core import rules
from app.knowledge.citations import cite
from app.models.base import new_id
from app.schemas.agents import GeneratedDocument, PolicySetupInput, PolicySetupOutput
from app.schemas.enums import AgentId, EventType, Priority, StaffRole


@register_agent
class PolicySetupAgent(BaseInsuranceAgent):
    agent_id = AgentId.POLICY_SETUP
    name = "Policy Setup"
    description = "Validates bound terms against UW approval and issues the policy, documents, billing and welcome."
    input_model = PolicySetupInput
    output_model = PolicySetupOutput
    allowed_tools = frozenset({"get_quote", "get_uw_decision", "find_policy_for_quote", "validate_coverage_against_uw",
                               "issue_policy", "generate_policy_documents", "setup_billing_schedule",
                               "dispatch_welcome_comms"})
    reviewer_role = StaffRole.UW_OPS
    max_auto_financial_impact = rules.HITL_HIGH_IMPACT_PREMIUM  # GOV-AUTH §2.3
    default_entity_type = "quote"

    def entity_of(self, inp: PolicySetupInput):
        return "quote", inp.quote_id

    async def analyze(self, ctx: RunContext, inp: PolicySetupInput) -> AgentDecision:
        quote = await ctx.call_tool("get_quote", quote_id=inp.quote_id)
        state = await ctx.call_tool("find_policy_for_quote", quote_id=quote.id)
        if state.policy is not None:  # idempotent re-delivery: report what exists, change nothing
            pol = state.policy
            out = PolicySetupOutput(
                validation_status="PASSED", policy_id=pol.id, policy_number=pol.policy_number,
                documents_generated=[GeneratedDocument.model_validate(d) for d in pol.documents or []],
                billing_setup_status="ALREADY_EXISTS" if state.billing_account_number else "SKIPPED",
                billing_account_number=state.billing_account_number,
                welcome_notification_status="ALREADY_SENT" if state.welcome_sent else "SKIPPED",
                issuance_lifecycle_status="ALREADY_ISSUED")
            return AgentDecision(output=out, confidence=0.99, entity_type="policy", entity_id=pol.id,
                                 rationale=f"Quote {quote.quote_number} already issued as {pol.policy_number}; no action.")

        check = await ctx.call_tool("validate_coverage_against_uw", quote_id=quote.id,
                                    uw_decision_id=inp.uw_decision_id, payment_plan=inp.payment_plan)
        policy_id, account_id = new_id(), new_id()
        actions = [
            ProposedAction(tool="issue_policy", description="generate the policy number and record the policy",
                           financial_impact=quote.total_premium, arguments={"policy_id": policy_id, "quote_id": quote.id}),
            ProposedAction(tool="generate_policy_documents", description="declarations, jacket, ID card/evidence, endorsements",
                           arguments={"policy_id": policy_id}),
            ProposedAction(tool="setup_billing_schedule", description=f"{quote.payment_plan} schedule + down payment",
                           arguments={"policy_id": policy_id, "billing_account_id": account_id}),
            ProposedAction(tool="dispatch_welcome_comms", description="welcome package",
                           arguments={"policy_id": policy_id, "channels": [c.value for c in inp.welcome_channels]}),
        ]
        events = [EventSpec(event_type=EventType.POLICY_ISSUED, entity_type="policy", entity_id=policy_id,
                            payload={"quote_id": quote.id, "quote_number": quote.quote_number,
                                     "customer_id": quote.customer_id, "line_of_business": str(quote.line_of_business)})]
        citations = [cite("UW-GEN §6"), cite("SV-BIL §2.3")]
        citations += [mm.guideline_citation for mm in check.mismatches if mm.guideline_citation]

        if check.passed:
            out = PolicySetupOutput(validation_status="PASSED", policy_id=policy_id, billing_setup_status="CREATED",
                                    welcome_notification_status="SENT", issuance_lifecycle_status="ISSUED")
            rationale = (f"Bound quote {quote.quote_number} ({quote.package_tier}, ${quote.total_premium:,.2f}, "
                         f"{quote.payment_plan}) matches the approved underwriting terms on "
                         f"{', '.join(check.checks_performed)}; issuing the policy.")
            return AgentDecision(output=out, rationale=rationale, confidence=0.96, citations=list(dict.fromkeys(citations)),
                                 actions=actions, events=events, entity_type="quote", entity_id=quote.id)

        out = PolicySetupOutput(validation_status="MISMATCH_ESCALATED", mismatches=check.mismatches, policy_id=None,
                                billing_setup_status="SKIPPED", welcome_notification_status="SKIPPED",
                                issuance_lifecycle_status="PENDING_UW_REVIEW")
        detail = "; ".join(f"{mm.field}: bound {mm.bound_value} vs approved {mm.approved_value}" for mm in check.mismatches)
        citations.append(cite("GOV-AUTH §2.1"))
        return AgentDecision(
            output=out, confidence=0.95, citations=list(dict.fromkeys(citations)), actions=actions, events=events,
            rationale=f"Bound quote {quote.quote_number} deviates from the approved terms ({detail}); issuance held for "
                      "UW Operations review.",
            escalation=Escalation(reason=f"bound terms differ from underwriting approval: {detail}",
                                  task_type="BOUND_TERMS_MISMATCH", assigned_role=StaffRole.UW_OPS, priority=Priority.HIGH,
                                  financial_impact=quote.total_premium),
            entity_type="quote", entity_id=quote.id)

    async def on_executed(self, ctx: RunContext, output: PolicySetupOutput, executed: list[dict[str, Any]]):
        res = {e["tool"]: e["result"] for e in executed}
        if "issue_policy" not in res:
            return output
        pol = res["issue_policy"]["policy"]
        docs = res.get("generate_policy_documents", {}).get("documents", [])
        billing = res.get("setup_billing_schedule")
        welcome = res.get("dispatch_welcome_comms", {})
        return output.model_copy(update={
            "policy_id": pol["id"], "policy_number": pol["policy_number"],
            "documents_generated": [GeneratedDocument.model_validate(d) for d in docs],
            "billing_setup_status": billing["status"] if billing else "SKIPPED",
            "billing_account_number": billing["account_number"] if billing else None,
            "welcome_notification_status": welcome.get("status", "SKIPPED"),
            "issuance_lifecycle_status": "ALREADY_ISSUED" if res["issue_policy"]["duplicate"] else "ISSUED"})
