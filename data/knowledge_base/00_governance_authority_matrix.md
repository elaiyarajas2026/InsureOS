---
doc_code: GOV-AUTH
title: AI Decision Authority Matrix & Human-in-the-Loop Policy
category: GOVERNANCE
lines_of_business: ALL
version: 2026.2
effective_date: 2026-01-01
---
# AI Decision Authority Matrix & Human-in-the-Loop Policy

## 1. Purpose and Scope
This policy defines which decisions InsureOS AI agents may execute autonomously, which must be routed to a human reviewer through the Human Approval Queue, and the audit evidence every decision must leave behind. It applies to all ten production agents and to any batch or event-driven pipeline that invokes them.

## 2. Mandatory Escalation Triggers

### 2.1 Low Confidence
Any agent decision with a confidence score below **0.80** must pause and create a `PENDING` HITL task. The agent must not execute state-changing tool calls (policy issuance, payment release, external correspondence) while the task is pending.

### 2.2 Adverse Underwriting Actions
All underwriting declinations, non-renewals initiated by the carrier, and conditional overrides of appetite rules require sign-off by a licensed Underwriter before any broker or customer communication is dispatched. The AI may draft the letter but may never send it.

### 2.3 High Financial Impact
The following always require human approval regardless of confidence:
- Claim payments or reserves of **$25,000** or more.
- Any single policy with annual premium of **$50,000** or more.
- Fee waivers or premium credits outside the published servicing rules (SV-BIL).

### 2.4 Fraud Holds
Claims scored `HIGH` or `CRITICAL` by the Fraud/Risk Assessment Agent are placed on payment hold automatically and an SIU Investigation Case is opened. Only an SIU Investigator may release the hold.

## 3. Discretionary Pricing Authority
Retention or competitive credits up to **10%** of the renewal premium are within standard authority and may be applied by the Renewal Recommendation Agent. Credits above 10% require Supervisor approval. Credits may never reduce premium below the product minimum premium.

## 4. Straight-Through Processing Authority
Claims may be auto-adjudicated only when all STP criteria in CL-STP §2 are satisfied, the categorization confidence is at least **0.90**, and the fraud risk classification is `LOW`. Every STP payment is sampled at a 5% rate for post-payment quality review.

## 5. Audit Evidence Requirements

### 5.1 Required Fields
Every agent decision writes an immutable audit entry containing: `trace_id`, `agent_id`, masked inputs, tools called with payloads, confidence score, output, rationale, and latency in milliseconds.

### 5.2 Tamper Evidence
Audit entries are hash-chained: each entry stores the SHA-256 hash of the previous entry. Any edit to a historical entry breaks the chain and is detectable by the audit verification job.

### 5.3 PII Handling
Social security numbers, full dates of birth, bank account numbers, card numbers, email addresses and phone numbers are masked in audit inputs and logs. Unmasked values remain only in the system of record.

## 6. Reviewer Feedback Loop
Reviewer outcomes (`APPROVED`, `MODIFIED`, `REJECTED`) and free-text feedback are stored with the task. Underwriting, claim categorization and SIU dispositions are used as few-shot examples for future decisions of the same type.

## 7. Human Review Service Levels
HITL tasks carry a review deadline set from their priority when the task is created: **URGENT 4 hours**, **HIGH 1 business day (24 hours)**, **NORMAL 2 days (48 hours)**, **LOW 5 days (120 hours)**. A task assigned to a specialist role may also be resolved by a Supervisor. A reviewer who changes the proposed action records the decision as `MODIFIED` and must supply the replacement payload; the original proposal is preserved on the task for audit.
