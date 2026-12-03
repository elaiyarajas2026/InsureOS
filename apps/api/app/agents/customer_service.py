"""Agent 5 - Customer Service (SPEC §4.5).

Trigger: CUSTOMER_MESSAGE_RECEIVED. Classifies the message (intent, sentiment, life-event / new-loss /
cancellation signals), verifies the requester (SV-END §2.1) and handles the request inside its authority:

* routine endorsements (SV-END §3) are processed end to end - policy record, premium, billing, documents;
  anything outside self-service is referred to a specialist or underwriter through a HITL task that carries the
  ready-to-run endorsement, so approval applies it without re-keying;
* billing relief (SV-BIL §3-§4): grace extension, payment link, fee waiver - exceptions go to a specialist;
* claim status and policy questions are answered from the system of record (and the policy wording);
* complaints and cancellation threats get an immediate acknowledgement and a HIGH/URGENT human escalation.

Every conversation is recorded as a service case with its transcript. Secondary signals fan out as events:
LIFE_EVENT_DETECTED -> Agent 4 (cross-sell) and LOSS_REPORTED -> Agent 6 (FNOL).
"""
from __future__ import annotations

import re
import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.agents.registry import register_agent
from app.agents.runtime.base import AgentDecision, BaseInsuranceAgent, Escalation, EventSpec, ProposedAction, RunContext
from app.agents.runtime.llm import LLMTask
from app.agents.runtime.pii import mask_text
from app.core import rules, servicing
from app.knowledge.citations import cite
from app.models.base import new_id
from app.schemas.agents import (
    CustomerServiceInput,
    CustomerServiceOutput,
    EndorsementResult,
    EscalationPacket,
    PaymentResolution,
)
from app.schemas.enums import AgentId, CustomerIntent, EventType, Priority, ServiceCaseStatus, StaffRole

SYSTEM = (
    "You are the Customer Service Agent of a P&C insurer, replying to a policyholder. Be warm, clear and brief "
    "(at most 120 words). State only the facts provided - never promise coverage, payments or outcomes that are "
    "not in the facts, and never ask for card numbers or passwords. Keep every number and date exactly as given."
)
EXTRACT_SYSTEM = (
    "Extract the policy change the customer is asking for into the schema. Use null for anything the customer did "
    "not state - never guess a VIN, value, age or address."
)
CASE_NS = uuid.UUID("6f1c0a52-2b8e-4b7a-9f0e-5c3d1e2a4b60")
FNOL_CHANNEL = {"WEB_CHAT": "WEB_CHAT", "EMAIL": "EMAIL", "VOICE": "VOICE", "SMS": "MOBILE_APP"}
LIFE_EVENT_WORDS = {"MARRIAGE": "marriage", "NEW_HOME": "new home", "NEW_CHILD": "new baby", "NEW_VEHICLE": "new vehicle",
                    "RELOCATION": "move", "RETIREMENT": "retirement", "NEW_BUSINESS": "new business",
                    "TEEN_DRIVER": "new driver in the family"}
CLAIM_STATUS_WORDS = {"REGISTERED": "registered and awaiting review", "TRIAGED": "being reviewed", "IN_REVIEW": "under review",
                      "STP_APPROVED": "approved for payment", "PAYMENT_HOLD": "under review", "SIU_INVESTIGATION": "under review",
                      "SETTLED": "settled", "CLOSED_DENIED": "closed (not covered)", "CLOSED_NO_PAY": "closed without payment"}
URGENT_PATTERN = r"department of insurance|\battorney\b|\blawyer\b|\bsue\b|\bregulator"


class ResponseDraft(BaseModel):
    response: str = Field(min_length=1, max_length=2000)


def _wants(message: str) -> str:
    t = message.lower()
    if re.search(r"\bwaive|\blate fee|\bnsf fee|\bfee\b", t):
        return "FEE_WAIVER"
    if re.search(r"more time|extension|extend|can'?t pay|cannot pay|payday|grace", t):
        return "GRACE_EXTENSION"
    return "PAYMENT_LINK"


@register_agent
class CustomerServiceAgent(BaseInsuranceAgent):
    agent_id = AgentId.CUSTOMER_SERVICE
    name = "Customer Service"
    description = "Answers policyholder messages; processes routine endorsements and billing relief (SV-END, SV-BIL)."
    input_model = CustomerServiceInput
    output_model = CustomerServiceOutput
    allowed_tools = frozenset({"analyze_customer_message", "get_service_context", "check_endorsement_eligibility",
                               "process_routine_endorsement", "get_billing_relief_options", "apply_billing_relief",
                               "send_payment_link", "upsert_service_case", "record_life_events", "retrieve_guidelines",
                               "send_notification", "log_crm_interaction"})
    system_prompt = SYSTEM
    reviewer_role = StaffRole.SERVICE_SPECIALIST
    max_auto_financial_impact = rules.HITL_HIGH_IMPACT_PREMIUM  # GOV-AUTH §2.3
    default_entity_type = "customer"

    def entity_of(self, inp: CustomerServiceInput):
        return "customer", inp.customer_id

    # ------------------------------------------------------------------ analysis
    async def analyze(self, ctx: RunContext, inp: CustomerServiceInput) -> AgentDecision:
        sig = await ctx.call_tool("analyze_customer_message", message=inp.message)
        sc = await ctx.call_tool("get_service_context", customer_id=inp.customer_id, policy_number=inp.policy_number,
                                 message=inp.message)
        cust, pol = sc.customer, sc.policy
        masked = mask_text(inp.message)
        citations: list[str] = []
        actions: list[ProposedAction] = []
        events: list[EventSpec] = []

        if cust is None:  # nobody to serve yet: ask them to sign in / give the policy number
            out = CustomerServiceOutput(
                intent_classification=sig.intent, secondary_signals=sig.secondary_signals,
                customer_facing_response="Thanks for reaching out. To help with your policy I first need to verify who "
                                         "you are - please sign in to the customer portal or reply with your policy "
                                         "number and date of birth.",
                inquiry_resolution_status="PENDING_CUSTOMER",
                human_escalation_packet=EscalationPacket(escalate=False, sentiment=sig.sentiment),
                case_status_update="No case opened: requester not identified (SV-END §2.1).")
            return AgentDecision(output=out, confidence=0.9, citations=[cite("SV-END §2.1")],
                                 rationale=f"Intent {sig.intent.value}; requester could not be identified "
                                           f"({'; '.join(sc.issues) or 'no customer or policy reference'}) - asked to verify.")

        first = cust.first_name or "there"
        case_id = str(uuid.uuid5(CASE_NS, f"{cust.customer_id}:{inp.conversation_id}")) if inp.conversation_id else new_id()
        h = _Handling(intent=sig.intent, status="RESOLVED", case_status=ServiceCaseStatus.RESOLVED,
                      confidence=sig.confidence, facts=[])

        # ---- secondary signals (fan-out to Agents 4 and 6)
        if sig.life_events:
            actions.append(ProposedAction(tool="record_life_events", description="record life events on the profile",
                                          arguments={"customer_id": cust.customer_id, "source": "SERVICE_CHAT",
                                                     "life_events": [e.value for e in sig.life_events]}))
            events.append(EventSpec(event_type=EventType.LIFE_EVENT_DETECTED, entity_type="customer",
                                    entity_id=cust.customer_id,
                                    payload={"life_events": [e.value for e in sig.life_events], "context": masked[:500],
                                             "source": "CUSTOMER_SERVICE", "channel": inp.channel}))
            h.facts.append("Congratulations on your " + " and ".join(LIFE_EVENT_WORDS[e] for e in sig.life_events)
                           + "! A licensed advisor will reach out about coverage that fits your new situation.")
            citations.append(cite("PC-CAT §4.1"))
        if sig.new_loss and pol is not None:
            events.append(EventSpec(event_type=EventType.LOSS_REPORTED, entity_type="policy", entity_id=pol.id,
                                    payload={"policy_number": pol.policy_number, "channel": FNOL_CHANNEL[inp.channel],
                                             "raw_input": inp.message, "claimant_name": cust.display_name,
                                             "source": "CUSTOMER_SERVICE"}))
            h.facts.append(f"I'm sorry to hear about the loss. I've reported it on policy {pol.policy_number} and our "
                           "claims team will contact you shortly to complete your claim - please keep any photos and "
                           "receipts.")

        # ---- identity (SV-END §2.1): account changes need a verified requester
        if not sc.verified:
            h.status, h.case_status, h.confidence = "PENDING_CUSTOMER", ServiceCaseStatus.OPEN, 0.9
            h.facts.append("To keep your account secure, please confirm the date of birth on the policy (or sign in "
                           "to the portal) and I'll take care of this right away.")
            citations.append(cite("SV-END §2.1"))
        elif pol is None and sig.intent in (CustomerIntent.ENDORSEMENT_REQUEST, CustomerIntent.BILLING_ISSUE):
            h.status, h.case_status, h.confidence = "PENDING_CUSTOMER", ServiceCaseStatus.OPEN, 0.85
            h.facts.append("I couldn't find an active policy for this request - which policy is it about?")
        elif sig.intent is CustomerIntent.COMPLAINT_ESCALATION:
            await self._complaint(ctx, inp, sig, sc, h, citations)
        elif sig.intent is CustomerIntent.ENDORSEMENT_REQUEST:
            await self._endorsement(ctx, inp, sc, h, actions, events, citations)
        elif sig.intent is CustomerIntent.BILLING_ISSUE:
            await self._billing(ctx, inp, sc, h, actions, citations)
        elif sig.intent is CustomerIntent.CLAIM_STATUS:
            self._claim_status(inp, sig, sc, h)
        else:
            await self._policy_inquiry(ctx, inp, sc, h, actions, citations)

        if sig.cancellation_risk and h.escalation is None:
            # SV-END §4.3: a retention specialist must attempt a save before any cancellation
            h.escalation = Escalation(reason="customer signalled cancellation / shopping - one save attempt required "
                                             "(SV-END §4.3)", task_type="CANCELLATION_SAVE",
                                      assigned_role=StaffRole.RETENTION_SPECIALIST, priority=Priority.HIGH)
            h.status, h.case_status = "ESCALATED", ServiceCaseStatus.ESCALATED
            h.assign_role = StaffRole.RETENTION_SPECIALIST
            citations.append(cite("SV-END §4.3"))

        # ---- customer-facing response (LLM wording over deterministic facts)
        draft = h.draft or self._compose(first, h)
        resp = (await ctx.generate(LLMTask(
            name="draft_customer_response", system=SYSTEM, output_model=ResponseDraft,
            mock=lambda: ResponseDraft(response=draft),
            prompt=(f"Customer first name: {first}\nChannel: {inp.channel}\nCustomer message (PII masked): {masked}\n"
                    f"Intent: {sig.intent.value}; outcome: {h.status}\nFacts to convey:\n- " + "\n- ".join(h.facts or [draft])
                    + f"\nReference reply:\n{draft}")))).output.response

        escalated = h.escalation is not None
        policy_id = pol.id if pol else None
        summary = f"{sig.intent.value.replace('_', ' ').title()}: {h.summary or masked[:160]}"
        case_args = {"case_id": case_id, "customer_id": cust.customer_id, "policy_id": policy_id, "channel": inp.channel,
                     "intent": sig.intent.value, "status": h.case_status.value,
                     "priority": (h.escalation.priority if escalated else Priority.NORMAL).value, "summary": summary[:2000],
                     "customer_message": inp.message, "agent_response": resp, "sentiment": sig.sentiment,
                     "assign_role": (h.assign_role or (h.escalation.assigned_role if escalated else None)),
                     "resolution": resp if h.case_status is ServiceCaseStatus.RESOLVED else None}
        interim = [
            ProposedAction(tool="upsert_service_case", description=f"record the conversation ({h.case_status.value})",
                           arguments=case_args),
            ProposedAction(tool="log_crm_interaction", description="log the inbound message on the CRM timeline",
                           arguments={"idempotency_key": f"cs-in:{case_id}:{ctx.run.id}", "channel": inp.channel,
                                      "direction": "INBOUND",
                                      "interaction_type": "LIFE_EVENT" if sig.life_events and sig.intent is CustomerIntent.POLICY_INQUIRY
                                      else _interaction_type(sig.intent),
                                      "customer_id": cust.customer_id, "policy_id": policy_id,
                                      "subject": summary[:200], "content": inp.message, "intent": sig.intent.value,
                                      "sentiment": sig.sentiment}),
        ]
        if escalated:  # the approved proposal closes the loop: customer update + case resolved
            actions.append(ProposedAction(
                tool="send_notification", description="send the specialist-reviewed follow-up to the customer",
                arguments={"idempotency_key": f"cs-followup:{case_id}", "channel": "EMAIL", "template": "SERVICE_FOLLOW_UP",
                           "recipient": cust.email, "subject": "An update on your request", "customer_id": cust.customer_id,
                           "policy_id": policy_id, "body": h.follow_up or resp}))
            actions.append(ProposedAction(tool="upsert_service_case", description="close the case after the human action",
                                          arguments=case_args | {"status": "RESOLVED", "customer_message": None,
                                                                 "agent_response": h.follow_up or None,
                                                                 "resolution": h.follow_up or "Resolved by specialist"}))

        out = CustomerServiceOutput(
            intent_classification=sig.intent, secondary_signals=sig.secondary_signals, customer_facing_response=resp,
            inquiry_resolution_status=h.status, endorsement_processing_result=h.endorsement,
            payment_resolution_recommendation=h.payment,
            human_escalation_packet=EscalationPacket(
                escalate=escalated, reason=h.escalation.reason if escalated else None, sentiment=sig.sentiment,
                context_summary=(f"{summary}. Customer {cust.customer_number}, tenure {cust.tenure_years:.1f}y"
                                 + (f", policy {pol.policy_number}" if pol else "") + (". Open claims: "
                                 + ", ".join(c.claim_number for c in sc.claims if c.is_open) if any(c.is_open for c in sc.claims) else "")
                                 + f". Sentiment {sig.sentiment:+.2f}.") if escalated else None),
            case_status_update=f"Case {h.case_status.value.lower()}")
        rationale = (f"Intent {sig.intent.value} (confidence {sig.confidence:.2f}, sentiment {sig.sentiment:+.2f})"
                     + (f"; signals {', '.join(sig.secondary_signals)}" if sig.secondary_signals else "")
                     + f"; identity {'verified via ' + sc.verification_method if sc.verified else 'NOT verified'}"
                     + (f"; {h.summary}" if h.summary else "") + f" -> {h.status}.")
        entity = ("policy", pol.id) if pol is not None and sig.intent is CustomerIntent.ENDORSEMENT_REQUEST else ("customer", cust.customer_id)
        return AgentDecision(output=out, rationale=rationale, confidence=round(min(h.confidence, 0.97), 2),
                             citations=list(dict.fromkeys(citations)), actions=actions, events=events,
                             interim_actions=interim, escalation=h.escalation, entity_type=entity[0], entity_id=entity[1])

    # ------------------------------------------------------------------ intents
    async def _endorsement(self, ctx, inp, sc, h: _Handling, actions, events, citations) -> None:
        pol = sc.policy
        from datetime import date
        req = (await ctx.generate(LLMTask(
            name="extract_endorsement_request", system=EXTRACT_SYSTEM, output_model=servicing.EndorsementRequest,
            mock=lambda: servicing.extract_endorsement(inp.message, pol.line_of_business, date.today()),
            prompt=f"Policy line: {pol.line_of_business}. Today: {date.today()}. Customer message: {inp.message}"))).output
        chk = await ctx.call_tool("check_endorsement_eligibility", policy_id=pol.id, request=req.model_dump(mode="json"))
        citations += chk.citations
        etype = req.endorsement_type
        h.summary = req.description
        if chk.status == "NEEDS_INFO":
            h.status, h.case_status, h.confidence = "PENDING_CUSTOMER", ServiceCaseStatus.OPEN, min(h.confidence, 0.9)
            h.facts.append(f"To process the {etype.replace('_', ' ').lower()} we still need: {', '.join(chk.missing)}.")
            return
        rule = chk.citations[-1] if chk.citations else None
        details = "; ".join(chk.reasons) or (chk.summary or req.description)
        h.endorsement = EndorsementResult(endorsement_type=etype, status="PROCESSED" if chk.status == "PROCESSED" else chk.status,
                                          premium_change=chk.premium_change, effective_date=chk.effective_date,
                                          rule_citation=rule, details=details)
        endorse = ProposedAction(
            tool="process_routine_endorsement", description=f"{chk.summary or req.description} on {pol.policy_number}",
            financial_impact=abs(chk.premium_change),
            arguments={"policy_id": pol.id, "endorsement_id": new_id(), "request": req.model_dump(mode="json"),
                       "effective_date": (chk.effective_date or date.today()).isoformat(),
                       "premium_change": chk.premium_change, "annual_premium_change": chk.annual_premium_change})
        processed_event = EventSpec(event_type=EventType.ENDORSEMENT_PROCESSED, entity_type="policy", entity_id=pol.id,
                                    payload={"policy_number": pol.policy_number, "endorsement_type": etype,
                                             "premium_change": chk.premium_change, "summary": chk.summary})
        money = (f"Your premium changes by {'+' if chk.premium_change >= 0 else '-'}${abs(chk.premium_change):,.2f} for the "
                 "rest of the term" if chk.premium_change else "There is no change to your premium")
        if chk.status == "PROCESSED":
            actions.append(endorse)
            events.append(processed_event)
            h.facts.append(f"Done: {chk.summary} on policy {pol.policy_number}, effective {chk.effective_date:%b %d, %Y}. "
                           f"{money}. Updated documents are in the portal.")
            h.confidence = min(h.confidence, 0.95)
        elif chk.status == "REJECTED":
            h.facts.append(f"The change can't be made: {details}.")
            h.confidence = min(h.confidence, 0.9)
        elif chk.refer_to == "SALES":
            h.status, h.case_status, h.assign_role = "REFERRED", ServiceCaseStatus.OPEN, StaffRole.SALES_REP
            h.facts.append(f"This change needs a new policy ({details}). A licensed agent will contact you to quote it.")
        else:
            role = StaffRole.UNDERWRITER if chk.refer_to == "UNDERWRITER" else StaffRole.SERVICE_SPECIALIST
            actions.append(endorse)
            events.append(processed_event)
            h.status, h.case_status = "REFERRED", ServiceCaseStatus.ESCALATED
            h.escalation = Escalation(reason=f"endorsement outside self-service authority: {details}",
                                      task_type="ENDORSEMENT_REFERRAL", assigned_role=role, priority=Priority.NORMAL,
                                      financial_impact=abs(chk.premium_change) or None)
            who = "an underwriter" if role is StaffRole.UNDERWRITER else "a service specialist"
            h.facts.append(f"The request ({chk.summary or req.description}) needs review by {who} because {details}; "
                           "the change is prepared and will be applied once approved (usually within 1 business day).")
            h.follow_up = (f"Good news - your {etype.replace('_', ' ').lower()} on policy {pol.policy_number} has been approved "
                           f"and processed. {money}. Updated documents are in the portal.")

    async def _billing(self, ctx, inp, sc, h: _Handling, actions, citations) -> None:
        pol = sc.policy
        opts = await ctx.call_tool("get_billing_relief_options", policy_id=pol.id)
        by = {o.action: o for o in opts.options}
        want = _wants(inp.message)
        if opts.past_due_amount <= 0 and want != "FEE_WAIVER":
            nxt = f" Your next payment is due {sc.billing.next_due_date:%b %d, %Y}." if sc.billing and sc.billing.next_due_date else ""
            h.facts.append(f"The account ({opts.account_number}) is {opts.status.replace('_', ' ').lower()} with nothing past due.{nxt}")
            h.payment = PaymentResolution(action="NONE", approved=True, details="no past-due balance",
                                          rule_citation=cite("SV-BIL §3.1"))
            citations.append(cite("SV-BIL §3.1"))
            return
        o = by[want]
        citations.append(o.citation)
        h.summary = f"{want.replace('_', ' ').lower()} requested ({o.details})"
        h.payment = PaymentResolution(action=want, approved=o.approved, amount=o.amount, new_due_date=o.new_due_date,
                                      rule_citation=o.citation, details=o.details)
        link = by["PAYMENT_LINK"]
        link_action = ProposedAction(tool="send_payment_link", description=f"payment link for ${link.amount or 0:,.2f}",
                                     arguments={"policy_id": pol.id, "amount": link.amount or opts.past_due_amount,
                                                "link_key": f"{pol.id[:8]}-{ctx.run.id[:12]}",
                                                "channel": "SMS" if inp.channel == "SMS" else "EMAIL"})
        relief = None
        if want in ("GRACE_EXTENSION", "FEE_WAIVER"):
            relief = ProposedAction(tool="apply_billing_relief", description=o.details, financial_impact=o.amount if want == "FEE_WAIVER" else None,
                                    arguments={"policy_id": pol.id, "action": want, "relief_key": f"{want[:4]}-{ctx.run.id[:20]}",
                                               "new_grace_end": o.new_due_date.isoformat() if o.new_due_date else None})
        if o.approved:
            if relief:
                actions.append(relief)
            if link.approved:
                actions.append(link_action)
            if want == "GRACE_EXTENSION":
                h.facts.append(f"Approved a one-time {rules.GRACE_EXTENSION_MAX_DAYS}-day grace extension: the "
                               f"${o.amount:,.2f} past-due amount is now due by {o.new_due_date:%b %d, %Y} and coverage "
                               "stays in force. A secure payment link (valid 72 hours) has been sent.")
            elif want == "FEE_WAIVER":
                h.facts.append(f"The ${o.amount:,.2f} fee has been waived as a one-time courtesy.")
            else:
                h.facts.append(f"A secure payment link for ${o.amount:,.2f} (valid 72 hours) has been sent.")
            h.confidence = min(h.confidence, 0.93)
            return
        if o.requires_specialist and relief is not None:
            actions.append(relief)
            if link.approved:
                actions.append(link_action)
            h.status, h.case_status = "ESCALATED", ServiceCaseStatus.ESCALATED
            h.escalation = Escalation(reason=f"billing exception requested: {o.details}", task_type="BILLING_EXCEPTION",
                                      assigned_role=StaffRole.SERVICE_SPECIALIST,
                                      priority=Priority.HIGH if want == "GRACE_EXTENSION" else Priority.NORMAL,
                                      financial_impact=o.amount)
            grace = f" Coverage remains in force through {opts.grace_period_end:%b %d, %Y}." if opts.grace_period_end else ""
            h.facts.append(f"The request is outside what can be approved automatically ({o.details}); a billing "
                           f"specialist will review it today.{grace}")
            h.follow_up = (f"Your {want.replace('_', ' ').lower()} request on policy {pol.policy_number} has been approved"
                           + (f" - the new due date is {o.new_due_date:%b %d, %Y}." if o.new_due_date else "."))
            return
        if link.approved:
            actions.append(link_action)
            h.facts.append(f"{o.details}. A secure payment link for ${link.amount:,.2f} (valid 72 hours) has been sent.")
            citations.append(link.citation)
        else:
            h.facts.append(o.details + ".")

    async def _complaint(self, ctx, inp, sig, sc, h: _Handling, citations) -> None:
        urgent = sig.sentiment <= -0.7 or bool(re.search(URGENT_PATTERN, inp.message, re.I))
        role = StaffRole.RETENTION_SPECIALIST if sig.cancellation_risk else StaffRole.SERVICE_SPECIALIST
        h.status, h.case_status, h.assign_role = "ESCALATED", ServiceCaseStatus.ESCALATED, role
        h.escalation = Escalation(reason=f"complaint with sentiment {sig.sentiment:+.2f}"
                                         + ("; cancellation risk" if sig.cancellation_risk else "")
                                         + ("; regulatory/legal language" if re.search(URGENT_PATTERN, inp.message, re.I) else ""),
                                  task_type="COMPLAINT_ESCALATION", assigned_role=role,
                                  priority=Priority.URGENT if urgent else Priority.HIGH)
        hours = rules.HITL_REVIEW_SLA_HOURS["URGENT" if urgent else "HIGH"]
        open_claims = [c for c in sc.claims if c.is_open]
        context = (f" about claim {open_claims[0].claim_number}" if open_claims and re.search(r"claim|adjuster|repair", inp.message, re.I)
                   else "")
        h.summary = f"complaint{context}"
        h.draft = (f"I'm sorry, {sc.customer.first_name or 'there'} - that is not the experience we want for you. I've "
                   f"opened a priority case{context} and a {('retention' if sig.cancellation_risk else 'senior service')} "
                   f"specialist will personally contact you within {hours} hours.")
        h.follow_up = ("Following up on your concern: a specialist has reviewed your case and will walk you through the "
                       "resolution. Thank you for your patience.")
        citations.append(cite("GOV-AUTH §7"))

    def _claim_status(self, inp, sig, sc, h: _Handling) -> None:
        if sig.new_loss:
            h.summary = "new loss reported"
            return  # the loss fact was already added; FNOL owns the follow-up
        wanted = re.search(r"CLM-[\w-]+", inp.message, re.I)
        claims = [c for c in sc.claims if not wanted or c.claim_number.lower() == wanted.group(0).lower()]
        claims = [c for c in claims if c.is_open] or claims[:1]
        if not claims:
            h.status, h.case_status, h.confidence = "PENDING_CUSTOMER", ServiceCaseStatus.OPEN, min(h.confidence, 0.85)
            h.facts.append("I couldn't find that claim - could you share the claim number?")
            return
        for c in claims[:2]:
            adj = f", handled by {c.adjuster_name}" if c.adjuster_name else ""
            paid = f", ${c.paid_amount:,.2f} paid so far" if c.paid_amount else ""
            h.facts.append(f"Claim {c.claim_number} ({c.loss_cause.replace('_', ' ').lower()} on {c.loss_date:%b %d, %Y}) "
                           f"is {CLAIM_STATUS_WORDS.get(c.status, c.status.replace('_', ' ').lower())}{adj}{paid}.")
        h.summary = f"claim status {', '.join(c.claim_number for c in claims[:2])}"

    async def _policy_inquiry(self, ctx, inp, sc, h: _Handling, actions, citations) -> None:
        pol = sc.policy
        t = inp.message.lower()
        if pol is None:
            h.facts.append("No policy is on file for this customer yet.")
            return
        if re.search(r"id card|proof of insurance|evidence of insurance|declarations|dec page", t):
            docs = [d for d in pol.documents if d.get("document_type") in ("ID_CARD", "EVIDENCE_OF_INSURANCE", "DECLARATIONS")]
            links = ", ".join(f"{d['document_type'].replace('_', ' ').title()}: {d['url']}" for d in docs[-3:]) or \
                f"/documents/{pol.policy_number}"
            actions.append(ProposedAction(tool="send_notification", description="re-issue documents (SV-END §5)",
                                          arguments={"idempotency_key": f"docs:{pol.id}:{ctx.run.id}", "channel": "EMAIL",
                                                     "template": "DOCUMENT_REISSUE", "recipient": sc.customer.email,
                                                     "subject": f"Your documents - policy {pol.policy_number}",
                                                     "customer_id": sc.customer.customer_id, "policy_id": pol.id,
                                                     "body": f"Your requested documents: {links}"}))
            h.facts.append(f"The requested documents for {pol.policy_number} have been emailed and are in the portal.")
            citations.append(cite("SV-END §5"))
            return
        covs = {c["code"]: c for c in pol.coverages}
        facts = []
        if "deductible" in t:
            facts += [f"{c['name']} deductible: ${c['deductible']:,.0f}" for c in pol.coverages if c.get("deductible")]
        if re.search(r"limit|coverage|covered", t):
            facts += [f"{c['name']}: {c['limit']}" for c in pol.coverages[:6]]
        if re.search(r"renew|expir", t):
            facts.append(f"Policy term ends {pol.expiration_date:%b %d, %Y}")
        if re.search(r"premium|cost|price|how much", t):
            facts.append(f"Current term premium ${pol.total_premium:,.2f} ({pol.payment_plan.lower().replace('_', '-')})")
        if not facts:
            facts = [f"Policy {pol.policy_number} is {pol.status.lower()} through {pol.expiration_date:%b %d, %Y}"]
            if "COLL" in covs:
                facts.append(f"Collision deductible ${covs['COLL']['deductible']:,.0f}")
        if re.search(r"am i covered|covered for|does my policy cover", t):
            hits = await ctx.call_tool("retrieve_guidelines", query=inp.message[:300], k=2,
                                       category="POLICY_WORDINGS", line_of_business=pol.line_of_business)
            if hits.hits:
                citations += [x.citation for x in hits.hits]
                facts.append(f"The policy wording on this is {hits.hits[0].citation}; whether a specific loss is "
                             "covered is decided when a claim is reviewed")
        h.facts.append(f"For policy {pol.policy_number}: " + "; ".join(facts) + ".")

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _compose(first: str, h: _Handling) -> str:
        body = " ".join(h.facts) if h.facts else "Thanks for your message - we're looking into it."
        tail = {"PENDING_CUSTOMER": " Just reply here with those details and I'll take it from there.",
                "REFERRED": " We'll update you as soon as it's done.", "ESCALATED": "",
                "RESOLVED": " Is there anything else I can help with?"}[h.status]
        return f"Hi {first}! {body}{tail}"

    async def on_executed(self, ctx: RunContext, output: CustomerServiceOutput, executed: list[dict[str, Any]]):
        return _with_case(output, executed)

    async def on_escalated(self, ctx: RunContext, output: CustomerServiceOutput, task, interim):
        out = _with_case(output, interim)
        packet = out.human_escalation_packet.model_copy(update={
            "context_summary": f"{out.human_escalation_packet.context_summary or ''} HITL task {task.task_number}.".strip()})
        return out.model_copy(update={"human_escalation_packet": packet,
                                      "case_status_update": f"{out.case_status_update}; review task {task.task_number} "
                                                            f"assigned to {task.assigned_role}"})


class _Handling:
    def __init__(self, *, intent, status, case_status, confidence, facts):
        self.intent = intent
        self.status: str = status
        self.case_status: ServiceCaseStatus = case_status
        self.confidence: float = confidence
        self.facts: list[str] = facts
        self.summary: str | None = None
        self.draft: str | None = None
        self.follow_up: str | None = None
        self.escalation: Escalation | None = None
        self.assign_role: StaffRole | None = None
        self.endorsement: EndorsementResult | None = None
        self.payment: PaymentResolution | None = None


def _interaction_type(intent: CustomerIntent) -> str:
    return {CustomerIntent.COMPLAINT_ESCALATION: "COMPLAINT", CustomerIntent.BILLING_ISSUE: "INQUIRY",
            CustomerIntent.ENDORSEMENT_REQUEST: "ENDORSEMENT", CustomerIntent.POLICY_INQUIRY: "INQUIRY",
            CustomerIntent.CLAIM_STATUS: "CLAIM_UPDATE"}[intent]


def _with_case(output: CustomerServiceOutput, executed: list[dict[str, Any]]) -> CustomerServiceOutput:
    case = next((e["result"] for e in executed if e["tool"] == "upsert_service_case"), None)
    if not case:
        return output
    who = f", assigned to {case['assigned_name']}" if case.get("assigned_name") else ""
    packet = output.human_escalation_packet.model_copy(update={"service_case_number": case["case_number"]})
    return output.model_copy(update={"human_escalation_packet": packet,
                                     "case_status_update": f"Case {case['case_number']} {case['status'].lower()}{who}"})
