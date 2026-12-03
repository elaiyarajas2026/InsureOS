# MASTER BRD & SYSTEM PROMPT: Autonomous Insurance AI Agent Platform ("InsureOS")

## 1. Role & Execution Directives for the Coding Agent
You are a Principal Full-Stack & Agentic AI Architect. Your objective is to design and build **InsureOS**, an enterprise-grade, multi-agent insurance platform implementing 10 specialized AI agents across the end-to-end insurance lifecycle (Lead-to-Bind, Servicing-to-Renewal, and FNOL-to-Settlement).

### Strict Engineering Rules
1. **Work Incrementally by Phase:** Do NOT attempt to generate the entire codebase in a single pass. Follow the Phased Execution Plan in Section 8. Complete, test, and verify each phase before starting the next.
2. **Structured Outputs Only:** Every AI agent MUST accept strictly typed inputs and return deterministic, schema-validated JSON outputs (Pydantic v2 / Zod) alongside natural language rationales.
3. **Working Core System Simulation:** Because external legacy core insurance systems are not connected initially, build an internal **Core Insurance Mock Engine** (Policy Admin, Billing, Claims, CRM, Pricing Engine, SIU Watchlist, and Vector Knowledge Base) seeded with realistic synthetic datasets so every agent executes real tool calls and state mutations end-to-end.
4. **Human-in-the-Loop (HITL) & Auditability:** Every agent decision must emit an immutable audit log entry (`trace_id`, `agent_id`, `inputs`, `tools_called`, `confidence_score`, `output`, `latency_ms`). Low-confidence or high-financial-impact actions must pause execution and route to a Human Approval Queue.

---

## 2. Business Requirements Document (BRD)

### 2.1 Business Vision & Problem Statement
Insurance operations suffer from fragmented manual handoffs across lead qualification, underwriting review, quote generation, post-bind policy setup, customer servicing, renewal retention, and claims/fraud triage. InsureOS unifies 10 specialized AI agents on a shared event bus, shared enterprise memory, and role-based operational workbenches to reduce cycle times, eliminate manual re-keying, prevent premium leakage, and improve policyholder experience.

### 2.2 End-to-End Value Chain Orchestration (Inter-Agent Workflows)
The platform must support both **standalone agent invocation** and **automated multi-agent pipelines**:

* **Pipeline A — Acquisition, Underwriting & Issuance:**
  `Inbound Lead` → **Agent 10 (Lead Qualification)** → *(Qualified Lead)* → **Agent 9 (Underwriting Assist)** → *(Approved/Rated Risk)* → **Agent 3 (Quote Recommendation)** → *(Quote Bound)* → **Agent 1 (Policy Setup)**.
* **Pipeline B — Omnichannel Servicing, Growth & Retention:**
  `Customer Inquiry / Life Event / T-90 Days to Expiry` → **Agent 5 (Customer Service)** routes or triggers **Agent 4 (Upsell & Cross-sell Advisor)** on life-event detection, while **Agent 2 (Renewal Recommendation)** runs batch/event sweeps 90 days pre-renewal.
* **Pipeline C — Claims Intake, Triage & SIU Fraud Control:**
  `Incident Reported` → **Agent 6 (FNOL Intake)** → *(Claim Registered)* → **Agent 7 (Claim Categorization)** ⇄ **Agent 8 (Fraud/Risk Assessment)** *(runs in parallel/sequence before Straight-Through Processing [STP] or Senior Adjuster/SIU routing)*.

### 2.3 Target User Personas
1. **Sales Reps / Producers:** Consume qualified lead cards, quote packages, competitor benchmarks, and upsell pitch scripts.
2. **Underwriters:** Review risk summaries, guideline citations, SLA queues, and referral/declination drafts.
3. **Policy Servicing & Retention Specialists:** Monitor automated policy issuance, escalated service tickets, and high-churn renewal queues.
4. **Claims Adjusters & SIU Investigators:** Manage FNOL intakes, STP claim queues, senior adjuster escalations, and fraud network alerts.
5. **Platform Admins / AI Ops:** Monitor agent execution traces, token usage, confidence scores, SLA metrics, and HITL overrides.

---

## 3. Recommended Technical Architecture

* **Monorepo Structure:**
  * `/apps/web`: Next.js (App Router), TypeScript, Tailwind CSS, shadcn/ui, Recharts (analytics), React Flow (live agent workflow visualizer).
  * `/apps/api`: Python 3.12+, FastAPI, SQLAlchemy 2.0 (async), Pydantic v2, Celery/Redis or async background task runner for event-driven pipelines.
  * `/packages/agents` (or `/apps/api/agents`): LangGraph stateful multi-agent orchestration, shared Tool Registry (MCP-compatible pattern), RAG pipeline over Underwriting Guidelines & Policy Wordings.
* **Database & Storage:**
  * **PostgreSQL + pgvector:** Core relational tables (`customers`, `leads`, `submissions`, `quotes`, `policies`, `billing_accounts`, `claims`, `fraud_alerts`, `crm_interactions`, `agent_runs`, `hitl_approvals`) + vector embeddings for underwriting guidelines, product catalogs, and policy coverage rules.
* **Guardrails & Governance Layer:**
  * Confidence threshold router (e.g., `confidence < 0.80` or high-severity claim/decline automatically creates a `PENDING_APPROVAL` task).
  * PII masking middleware for logs and immutable `agent_audit_logs` table.

---

## 4. Detailed Functional Specifications for All 10 Agents

Implement each agent as an independent, modular LangGraph workflow/node with dedicated system prompts, restricted tool access, strict input/output Pydantic models, and explicit escalation triggers.

### Agent 1: Policy Setup Agent
* **Trigger:** Quote status transitions to `BOUND`.
* **Business Goal:** Automate post-bind policy issuance, eliminating multi-day manual verification, document creation, and billing setup delays.
* **Inputs:** Bound quote data, underwriting decision, customer information, coverage details & premium breakdown, policy effective dates & terms.
* **Key Capabilities & Tools:**
  1. `validate_coverage_against_uw(quote_id, uw_decision_id)` — Cross-checks bound terms, deductibles, and endorsements against approved underwriting terms.
  2. `generate_policy_number_and_record(quote_id)` — Creates master policy record in Policy Admin DB.
  3. `generate_policy_documents(policy_id)` — Renders policy declarations schedule and endorsement PDFs/templates.
  4. `setup_billing_schedule(policy_id, payment_plan)` — Initializes installment ledger and autopay/invoice instructions.
  5. `dispatch_welcome_comms(customer_id, policy_id, channels=['email','sms'])` — Sends welcome kit and portal link.
* **Expected Structured Output:**
  * `validation_status` (`PASSED` | `MISMATCH_ESCALATED`), `policy_number`, `documents_generated` (URLs/IDs), `billing_setup_status`, `welcome_notification_status`, `issuance_lifecycle_status`.
* **HITL Escalation:** Any discrepancy between bound quote terms and underwriting approval pauses issuance and routes to Underwriting Ops.

### Agent 2: Renewal Recommendation Agent
* **Trigger:** Scheduled sweep at `T-90`, `T-60`, and `T-30` days before policy expiration, or on-demand portfolio scan.
* **Business Goal:** Predict churn/lapse risk early, quantify rate-increase sensitivity, and generate personalized retention offers and outreach plans.
* **Inputs:** Policy renewal data, customer profile & engagement history, claims history, proposed renewal premium/rate change, market pricing & competitor benchmarks, historical renewal outcomes.
* **Key Capabilities & Tools:**
  1. `calculate_churn_propensity(policy_id)` — Computes churn score (0–100) and retention probability.
  2. `analyze_rate_change_impact(current_premium, renewal_premium, claims_history)` — Evaluates elasticity/price shock.
  3. `generate_retention_offers(policy_id, churn_score)` — Proposes eligible discounts (multi-policy, loyalty, deductible adjustment, telematics).
  4. `schedule_renewal_comms_or_flag_agent(policy_id, risk_tier)` — Automates renewal notices for low-risk accounts; creates priority outreach tasks for high-risk accounts.
* **Expected Structured Output:**
  * `churn_risk_score`, `retention_probability`, `high_risk_outreach_flag` (bool), `personalized_retention_offers[]`, `premium_change_impact_summary`, `automated_notice_status`, `agent_renewal_action_plan`.
* **HITL Escalation:** Retention discounts exceeding standard underwriting authority (e.g., >10% discretionary credit) require supervisor approval.

### Agent 3: Quote Recommendation Agent
* **Trigger:** Underwriting risk approved or Sales Rep initiates quote generation.
* **Business Goal:** Generate optimal coverage tiers, benchmark against competitor pricing, explain coverage gaps in plain language, and equip agents with high-converting rationale scripts.
* **Inputs:** Customer risk profile, requested coverage requirements, pricing engine outputs, competitor quote & rate benchmarks, customer demographics & policy history, product catalog & underwriting guidelines (via RAG).
* **Key Capabilities & Tools:**
  1. `query_pricing_engine(risk_profile, coverages)` — Calculates Good / Better / Best tiered quote packages.
  2. `benchmark_competitor_rates(line_of_business, zip_code, risk_tier)` — Compares quote against market benchmarks.
  3. `detect_coverage_gaps(customer_profile, requested_coverages)` — Identifies underinsured exposures in plain language.
  4. `generate_quote_talking_script(quote_packages, gaps, benchmarks)` — Produces sales-ready rationale script.
* **Expected Structured Output:**
  * `recommended_coverage_options[]`, `personalized_quote_packages[]` (Basic/Recommended/Premier), `plain_language_coverage_gap_analysis`, `competitive_pricing_comparison`, `premium_optimization_tips[]`, `agent_talking_script`, `quote_conversion_likelihood_score`.

### Agent 4: Upsell & Cross-sell Advisor Agent
* **Trigger:** CRM life-event webhook (marriage, new home, new vehicle, child, relocation), claim closure, renewal touchpoint, or service interaction completion.
* **Business Goal:** Proactively uncover protection gaps across a customer's household/portfolio to grow Customer Lifetime Value (LTV).
* **Inputs:** Existing policy portfolio, claims history, customer profile & CRM interaction logs, life-event triggers, product catalog & bundle eligibility rules, engagement history.
* **Key Capabilities & Tools:**
  1. `analyze_household_protection_gaps(customer_id, life_events)` — Cross-references current policies against life stage and asset profile.
  2. `match_cross_sell_products(customer_id, gaps)` — Recommends complementary lines (e.g., Umbrella, Home, Auto, Life, Cyber/Valuable Articles) + bundle savings.
  3. `generate_personalized_pitch(customer_id, recommended_products, trigger_event)` — Crafts empathetic, timing-aware script and triggers CRM campaign/task.
* **Expected Structured Output:**
  * `coverage_gap_analysis`, `upsell_cross_sell_recommendations[]`, `personalized_product_bundles[]`, `outreach_priority_rank`, `tailored_sales_pitch_script`, `conversion_propensity_score`, `campaign_trigger_notification`.

### Agent 5: Customer Service Agent
* **Trigger:** Inbound customer message via Web Chat, Email, or Voice transcript.
* **Business Goal:** Deliver 24/7 omnichannel resolution for policy inquiries, billing questions, and routine endorsements while escalating complex cases seamlessly with full context.
* **Inputs:** Customer query (chat/email/voice transcript), policy details, billing & payment ledger, customer interaction history, coverage & endorsement eligibility rules, active claims/servicing records.
* **Key Capabilities & Tools:**
  1. `classify_customer_intent(message)` — Categorizes intent (`POLICY_INQUIRY`, `BILLING_ISSUE`, `ENDORSEMENT_REQUEST`, `CLAIM_STATUS`, `COMPLAINT_ESCALATION`).
  2. `lookup_policy_and_billing(customer_id)` — Retrieves real-time coverage schedules, ID cards, due dates, and payment status.
  3. `process_routine_endorsement(policy_id, change_payload)` — Executes permitted mid-term changes (address update, mortgagee change, vehicle/driver swap within rules, deductible update).
  4. `resolve_billing_issue(account_id, action)` — Processes grace-period extension, payment retry link, or fee waiver check.
  5. `escalate_to_human_specialist(conversation_id, summary, sentiment)` — Transfers complex/angry/out-of-authority cases.
* **Expected Structured Output:**
  * `intent_classification`, `customer_facing_response`, `inquiry_resolution_status`, `endorsement_processing_result` (optional), `payment_resolution_recommendation` (optional), `human_escalation_packet` (bool + context summary), `case_status_update`.
* **Cross-Agent Hook:** If the customer mentions a life event (e.g., "I just bought a house") or a new loss ("I crashed my car"), emit an event to **Agent 4** or **Agent 6** respectively.

### Agent 6: FNOL Intake Agent (First Notice of Loss)
* **Trigger:** New loss submission via Web Portal, Mobile App, Email, or Voice transcript.
* **Business Goal:** Empathetically capture structured incident details across channels, validate active policy coverage at time of loss, register the claim, and acknowledge the claimant immediately.
* **Inputs:** Policy information, raw FNOL submission (form/voice/email/chat), customer & claimant details, uploaded metadata/photos/police report text, policy coverage rules & exclusions.
* **Key Capabilities & Tools:**
  1. `extract_fnol_entities(raw_input, attachments)` — Uses multimodal/NLP extraction for date/time of loss, location, cause of loss, involved parties, injuries, and damages.
  2. `validate_coverage_at_loss_date(policy_id, loss_date, loss_type)` — Verifies policy was in force, deductible, limits, and applicable exclusions.
  3. `register_claim_record(policy_id, structured_fnol, coverage_status)` — Generates unique `claim_number` and initializes reserve placeholder.
  4. `send_claimant_acknowledgment(claim_id, claimant_contact)` — Dispatches empathetic confirmation with claim number and next steps.
* **Expected Structured Output:**
  * `structured_incident_summary`, `policy_coverage_validation_status` (`IN_FORCE_COVERED` | `EXCLUSION_WARNING` | `LAPSED_POLICY`), `claim_number`, `initial_severity_estimate`, `preliminary_risk_flags[]`, `acknowledgment_notification_status`.
* **Cross-Agent Hook:** Automatically emits `CLAIM_REGISTERED` event to trigger **Agent 7** and **Agent 8**.

### Agent 7: Claim Categorization Agent
* **Trigger:** `CLAIM_REGISTERED` event from Agent 6 or new claim document upload.
* **Business Goal:** Triage claims accurately by type, complexity, and severity; route low-risk simple claims to Straight-Through Processing (STP) and assign complex claims to specialized senior adjusters.
* **Inputs:** Structured FNOL data, policy & coverage details, claim documents & damage assessments, historical claims benchmarks, fraud/risk markers (from Agent 8), insurer categorization & STP business rules.
* **Key Capabilities & Tools:**
  1. `assess_claim_complexity_and_severity(claim_id)` — Evaluates injury presence, multi-party liability, estimated payout band, and subrogation potential.
  2. `evaluate_stp_eligibility(claim_id, fraud_score, severity, reserve_estimate)` — Checks if claim qualifies for auto-adjudication (e.g., clear coverage, low dollar threshold, `fraud_score < Low threshold`).
  3. `match_adjuster_skill_and_workload(claim_type, complexity, jurisdiction)` — Recommends optimal adjuster queue or STP fast-track.
* **Expected Structured Output:**
  * `claim_type_classification`, `complexity_tier` (`SIMPLE` | `MODERATE` | `COMPLEX` | `CATASTROPHIC`), `severity_level`, `fraud_risk_indicators[]`, `stp_auto_adjudication_eligible` (bool), `recommended_adjuster_assignment`, `priority_routing_decision`, `categorization_confidence_score`.
* **HITL Escalation:** STP auto-payout only triggers if `stp_auto_adjudication_eligible == true`, `categorization_confidence_score >= 0.90`, and Agent 8 `fraud_risk_classification == 'LOW'`; otherwise routes to human adjuster.

### Agent 8: Fraud / Risk Assessment Agent
* **Trigger:** Runs on `CLAIM_REGISTERED` (in concert with Agent 7) and re-evaluates upon supplementary claim bills/provider submissions.
* **Business Goal:** Score every claim in real time for opportunistic and organized fraud while minimizing false positives on legitimate claimants.
* **Inputs:** Claim details & FNOL data, historical claims records, customer & repair/medical provider profiles, entity network/relationship graph data, internal SIU watchlists, external fraud database alerts, prior SIU investigation outcomes (feedback loop).
* **Key Capabilities & Tools:**
  1. `detect_claim_anomalies(claim_id, policy_history)` — Checks red flags (e.g., loss shortly after policy bind/coverage increase, inconsistent incident narrative, duplicate metadata, repeat claimant).
  2. `cross_reference_watchlists(claimant, providers, vin_or_property)` — Queries SIU watchlists and external NICB/industry alert mocks.
  3. `analyze_entity_network_links(claim_id)` — Detects shared addresses, phone numbers, attorneys, or medical/body-shop rings across historical claims.
  4. `generate_siu_fraud_report(claim_id, findings)` — Compiles evidence dossier for Special Investigations Unit (SIU).
* **Expected Structured Output:**
  * `fraud_probability_score` (0–100), `fraud_risk_classification` (`LOW` | `MEDIUM` | `HIGH` | `CRITICAL`), `anomaly_detection_findings[]`, `watchlist_database_matches[]`, `suspicious_network_indicators[]`, `siu_escalation_recommended` (bool), `fraud_alert_report_markdown`.
* **HITL Escalation:** `HIGH` or `CRITICAL` scores automatically place a payment hold on the claim and create an SIU Investigation Case; `CONFIRMED_FRAUD` / `FALSE_POSITIVE` investigator disposition writes back to historical memory for few-shot continuous learning.

### Agent 9: Underwriting Assist Agent
* **Trigger:** New broker/direct application submission or complex risk referral.
* **Business Goal:** Accelerate underwriting cycle time with automated risk synthesis, exact underwriting guideline retrieval, SLA tracking, and instant referral/declination letter drafting.
* **Inputs:** Application/submission data, underwriting guidelines & risk appetite rules (RAG), customer & property/commercial risk details, loss run history & external risk feeds (weather/hazard/credit scores), historical underwriting decisions, broker & quote metadata.
* **Key Capabilities & Tools:**
  1. `retrieve_uw_guidelines(line_of_business, risk_attributes)` — Vector search over underwriting manuals with exact section citations.
  2. `evaluate_risk_and_appetite(submission_id, external_hazard_data)` — Scores risk appetite fit (`IN_APPETITE`, `CONDITIONAL_REFER`, `OUT_OF_APPETITE`).
  3. `draft_uw_correspondence(submission_id, decision_type, reasons)` — Generates compliant broker referral information requests or adverse/declination letter drafts.
  4. `monitor_submission_sla(submission_id)` — Calculates aging, SLA breach risk, and queue priority rank.
* **Expected Structured Output:**
  * `underwriting_recommendation` (`APPROVE` | `APPROVE_WITH_CONDITIONS` | `REFER` | `DECLINE`), `cited_guidelines_and_appetite_rules[]`, `comprehensive_risk_summary`, `letter_draft` (referral/declination text), `sla_status_and_aging_alert`, `submission_priority_rank`, `decision_audit_rationale`.
* **HITL Escalation:** Binding underwriting declinations or conditional overrides require human Underwriter sign-off before external broker dispatch.

### Agent 10: Lead Qualification Agent
* **Trigger:** New inbound lead captured from CRM, Web Quote Funnel, Aggregator, or Marketing Campaign.
* **Business Goal:** Score, validate eligibility, tier, and route inbound leads immediately while equipping sales reps with actionable Lead Summary Cards.
* **Inputs:** CRM lead payload, prospect demographics, website & digital behavioral signals, marketing campaign touchpoints, prior quote/policy history, lead source metadata, baseline underwriting eligibility rules.
* **Key Capabilities & Tools:**
  1. `check_baseline_eligibility(lead_data)` — Screens out ineligible jurisdictions, excluded risks, or invalid contact records.
  2. `score_lead_conversion_propensity(lead_data, digital_behavior, prior_history)` — Computes qualification score (0–100) and conversion probability.
  3. `assign_optimal_sales_rep(lead_tier, product_line, territory)` — Matches high-intent leads (`HOT`/`WARM`) to licensed reps by specialty and capacity; routes `COLD` leads to automated nurture.
  4. `build_lead_summary_card(lead_id)` — Produces concise executive summary and next-best-action for the assigned producer.
* **Expected Structured Output:**
  * `lead_qualification_score` (0–100), `conversion_probability`, `lead_tier` (`HOT` | `WARM` | `NURTURE` | `INELIGIBLE`), `eligibility_check_status`, `recommended_sales_rep`, `sales_ready_lead_summary_card`, `next_best_action`.

---

## 5. Shared Platform Services & Data Architecture

1. **Unified Event Bus & Orchestrator:**
   * Implement an internal event dispatcher (`emit_event(event_type, payload)`) that logs every state transition and triggers downstream agents automatically when Auto-Orchestration Mode is enabled.
2. **RAG Knowledge Base (`/data/knowledge_base`):**
   * Seed Markdown documents for: (a) Personal & Commercial Auto/Property Underwriting Guidelines, (b) Policy Coverage Wordings & Exclusions, (c) Endorsement & Billing Servicing Rules, and (d) Claims STP & SIU Fraud Indicators. Index them for semantic retrieval with citations.
3. **Human-in-the-Loop (HITL) Governance Engine:**
   * Central `hitl_tasks` table (`PENDING`, `APPROVED`, `MODIFIED`, `REJECTED`). Reviewer feedback must be stored to demonstrate the learning loop required by Agents 7, 8, and 9.
4. **Observability & Audit Ledger:**
   * Track per-agent latency, token usage, tool call payloads, confidence scores, STP rate, SLA compliance, and end-to-end workflow graphs.

---

## 6. Frontend UI Modules (`/apps/web`)

Build a clean, modern enterprise UI with role-based navigation:
1. **Command Center (Executive & AI Ops Dashboard):** Live KPI cards (Active Policies, Claims STP %, Fraud Blocked $, Avg UW Cycle Time, Lead Conversion %), real-time Multi-Agent Event Stream, and interactive Pipeline Visualizer showing handoffs across the 10 agents.
2. **Growth & Underwriting Workbench (Agents 10, 9, 3, 1):**
   * Prioritized Lead Queue with Sales-Ready Lead Summary Cards (Agent 10).
   * Underwriter Desk with Risk Summary, cited guidelines, SLA badges, and 1-click Referral/Decline letter review (Agent 9).
   * Quote Studio with Good/Better/Best tiers, Competitor Benchmarks, and Talking Scripts (Agent 3) + 1-click **"Bind & Run Policy Setup Agent"** button showing live post-bind checklist execution (Agent 1).
3. **Policy Servicing & Retention Hub (Agents 2, 4, 5):**
   * Interactive Omnichannel Customer Simulator (Chat/Email/Voice transcript input) powered by Agent 5.
   * Renewal Risk Radar (T-90 churn scores, rate-impact charts, retention offers from Agent 2) & Household Upsell Opportunities with pitch scripts (Agent 4).
4. **Claims & SIU Triage Console (Agents 6, 7, 8):**
   * Omnichannel FNOL Intake Simulator (Agent 6).
   * Triage Board showing STP Auto-Adjudicated vs. Escalated Claims (Agent 7) paired with Fraud Probability Gauges, Entity Network Alerts, and SIU Fraud Dossiers (Agent 8).
5. **HITL Approval Queue & Audit Explorer:** Unified inbox to approve/override paused agent decisions and inspect full JSON reasoning traces.

---

## 7. Non-Functional Requirements
* **Configurability:** LLM provider/model must be configurable via environment variables (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY`), PLUS include a deterministic **Demo/Fallback Mock LLM Mode** if no API key is set so automated tests and UI demos never crash.
* **Reliability:** Idempotent tool execution (e.g., re-running Policy Setup on an already-issued quote must not generate duplicate policies or duplicate welcome emails).
* **Security & Compliance:** Role-based UI views, strict schema validation on all tool inputs, and tamper-evident audit logs explaining *why* an underwriting, pricing, or claims decision was recommended.

---

## 8. Phased Execution Plan for the Coding Agent

Execute this build strictly in the following 6 phases:

* **Phase 1 — Foundation, Database Schema & Seeded Mock Core Systems:**
  Scaffold monorepo (`/apps/api`, `/apps/web`), PostgreSQL/SQLite-compatible SQLAlchemy models, seed script with realistic customers, leads, submissions, policies, claims, SIU watchlists, and RAG guideline documents. Expose REST CRUD endpoints for core entities.
* **Phase 2 — Agent Runtime, Tool Registry, Audit Logger & HITL Engine:**
  Build the base `BaseInsuranceAgent` abstraction, LangGraph state/event bus, structured output validator, RAG retriever, audit trace logger, and HITL approval queue service.
* **Phase 3 — Acquisition & Issuance Pipeline (Agents 10, 9, 3, 1):**
  Implement Agents 10, 9, 3, and 1 with all tools, unit tests, and end-to-end `Lead -> UW -> Quote -> Bind -> Policy Setup` orchestration test.
* **Phase 4 — Servicing, Cross-Sell & Renewal Pipeline (Agents 5, 4, 2):**
  Implement Agents 5, 4, and 2, including endorsement state updates, life-event cross-sell triggers, and T-90 renewal churn batch runner.
* **Phase 5 — Claims & Fraud Pipeline (Agents 6, 7, 8):**
  Implement Agents 6, 7, and 8, ensuring `FNOL -> Coverage Check -> Fraud Scoring + Claim Categorization -> STP or SIU/Adjuster Escalation` works seamlessly.
* **Phase 6 — Enterprise Frontend Workbenches & E2E Verification:**
  Build the Next.js dashboards, interactive chat/FNOL simulators, pipeline visualizer, and HITL approval inbox. Verify every workflow end-to-end.

**Start now by summarizing your architecture plan for Phase 1, creating the project directory structure, defining all database schemas and Pydantic contracts, and writing the realistic insurance seed data generator.**