# InsureOS

Multi-agent insurance platform: 10 specialized AI agents across Lead-to-Bind, Servicing-to-Renewal and
FNOL-to-Settlement, running against an internal **Core Insurance Mock Engine**. See [SPEC.md](SPEC.md).

## Build status

| Phase | Scope | Status |
|---|---|---|
| 1 | Monorepo, DB schema, Pydantic contracts, Core Mock Engine APIs, RAG knowledge base, synthetic seeder | **Done** |
| 2 | Agent runtime, tool registry, event bus, audit ledger, HITL engine, RAG retriever | **Done** |
| 3 | Agents 10, 9, 3, 1 (acquisition & issuance), Lead → UW → Quote → Bind → Policy orchestration | **Done** |
| 4 | Agents 5, 4, 2 (servicing, cross-sell, renewal), endorsements, life-event fan-out, T-90 renewal sweep | **Done** |
| 5 | Agents 6, 7, 8 (claims & fraud) | Next |
| 6 | Next.js workbenches & E2E | — |

## Layout

```
apps/api/                 FastAPI + SQLAlchemy 2 (async) + Pydantic v2
  app/models/             28 tables: CRM, Policy Admin, Billing, Claims, SIU, governance, knowledge base
  app/schemas/            enums, per-LOB risk contracts, REST contracts, 10 agent I/O contracts
  app/core/               rules (KB-cited thresholds), catalog, pricing, billing, numbering,
                          underwriting rules engine, lead eligibility/scoring, shared quote rating context,
                          servicing (SV-END/SV-BIL), retention churn/offers (PC-CAT §5), cross-sell gaps (PC-CAT §4)
  app/api/                generic typed CRUD factory + composite endpoints (Customer 360, pricing, KB search...)
  app/knowledge/          markdown -> cited chunks indexer, hybrid BM25 + vector retriever (pgvector on Postgres)
  app/seed/               deterministic synthetic data generator + CLI
  app/agents/runtime/     BaseInsuranceAgent (LangGraph), LLM layer, tool registry, event bus, HITL, audit, PII
  app/agents/tools/       MCP-style tools over the mock engine (shared, acquisition, servicing, retention)
  app/agents/*.py         implemented agents (Phase 3: lead_qualification, underwriting_assist,
                          quote_recommendation, policy_setup; Phase 4: customer_service,
                          upsell_cross_sell, renewal_recommendation) + renewal_sweep batch runner
  app/agents/registry.py  agent catalog + event -> agent subscriptions (value-chain orchestration)
  migrations/             Alembic (async; SQLite + PostgreSQL)
  tests/                  131 tests (seed integrity, API, engines, contracts, agent runtime, migrations,
                          acquisition + servicing/retention agents, end-to-end value chains)
apps/web/                 Next.js workbenches (Phase 6)
data/knowledge_base/      13 RAG source documents (UW guidelines, wordings, servicing, claims/SIU, catalog, governance)
```

## Quick start (API)

```bash
cd apps/api
uv venv -p 3.12 .venv && . .venv/bin/activate      # or python3.12 -m venv .venv
uv pip install -e ".[dev]"                          # or pip install -e ".[dev]"
python -m app.seed                                   # SQLite by default: apps/api/insureos.db
uvicorn app.main:app --reload                        # http://localhost:8000/docs
pytest                                               # runs against a temp SQLite DB
```

Seeder options: `python -m app.seed --seed 42 --as-of 2026-12-01 --manifest-out demo.json`.
Data is generated relative to `--as-of` (default: today) so renewal windows, SLAs and grace periods stay realistic.

PostgreSQL works out of the box (`docker compose up -d db`, then
`DATABASE_URL=postgresql+asyncpg://insureos:insureos@localhost:5432/insureos`). The test suite runs against it with
`TEST_DATABASE_URL=postgresql+asyncpg://...  pytest`.

## Agent runtime (Phase 2)

Every agent subclasses `BaseInsuranceAgent` and runs inside a LangGraph state machine:

```
prepare -> analyze -> validate -> govern --auto------> act -------> finalize (run record + audit entry, one commit)
                                         \-escalate--> escalate --/   then dispatch emitted events
```

- **analyze** reads through typed tools, the KB retriever and the LLM, and returns an `AgentDecision`
  (output, rationale, confidence, citations, proposed actions, events). State-changing tools are blocked here.
- **validate** enforces the agent's Pydantic output contract and drops citations that do not exist in the KB.
- **govern** routes to a human when confidence < 0.80, the agent asks for review, or a proposed action's
  financial impact exceeds the agent's authority (GOV-AUTH §2). Escalated runs execute nothing; the proposal is
  stored on the HITL task and executed in a linked run only after `APPROVED`/`MODIFIED`.
- **Audit**: one hash-chained, PII-masked ledger entry per decision; `GET /api/v1/audit-logs/verify` detects edits.
- **Events**: transactional outbox; subscribers run after commit with `"{event_id}:{agent_id}"` idempotency keys.
  `PUT /api/v1/orchestration/mode` toggles auto-orchestration and inline/background dispatch.
- **LLM**: deterministic mock with no key. `ANTHROPIC_API_KEY` (official SDK, structured outputs),
  `OPENAI_API_KEY` or `GEMINI_API_KEY` switch to live models; answers are schema-validated, get one repair round,
  then fall back to the deterministic answer (flagged `llm_fallback_used` on the run).

Key endpoints: `GET /agents`, `POST /agents/{id}/run`, `GET /tools`, `POST /tools/{name}/call` (read-only tools),
`GET /knowledge/retrieve`, `GET /hitl/queue`, `POST /hitl-tasks/{id}/resolve`, `POST /events`,
`GET /traces/{trace_id}`, `GET /observability/metrics`.

Schema migrations: `alembic upgrade head` (uses `DATABASE_URL`; or `alembic -x url=... upgrade head`).
The dev server and tests still create tables directly, so migrations are only needed for managed databases.

## Acquisition value chain (Phase 3)

```
POST /leads ──LEAD_CAPTURED──▶ Agent 10 Lead Qualification ──▶ tier, rep assignment, rep notified
POST /submissions ──SUBMISSION_RECEIVED──▶ Agent 9 Underwriting Assist
        APPROVE ──RISK_APPROVED──▶ Agent 3 Quote Recommendation ──▶ 3 PRESENTED quotes (QUOTE_GENERATED)
        REFER / DECLINE ──▶ HITL task for a licensed underwriter (GOV-AUTH §2.2); letter sent only after sign-off
POST /quotes/{id}/bind ──QUOTE_BOUND──▶ Agent 1 Policy Setup
        terms match ──▶ policy number, documents, billing schedule + down payment, welcome (POLICY_ISSUED)
        mismatch ──▶ HITL task for UW Operations; issuance resumes on approval
```

- **Agent 10** screens UW-GEN §2-§3 eligibility, scores intent/fit/source/timing (0-100) into HOT/WARM/NURTURE/
  INELIGIBLE, assigns the best licensed rep with capacity (§3.6) and writes a sales-ready summary card.
- **Agent 9** runs a deterministic guideline engine (`app/core/underwriting.py`): every rule that fires is returned
  with its KB citation, and the recommendation is the most severe outcome (UW-GEN §6). It also tracks the SLA clock
  and queue rank, and drafts the risk summary and broker letter. Approvals store the approved terms: tiers, minimum
  deductibles, required endorsements, and rated premiums per plan with a 5% tolerance.
- **Agent 3** rates Basic / Recommended / Premier within those terms (deductible floors enforced). It adds a
  plain-language coverage-gap analysis, a competitor position, discount tips, a talking script and a conversion
  likelihood. A premium of $50,000 or more needs approval (GOV-AUTH §2.3).
- **Agent 1** validates the bound quote against the approved terms (tier, deductibles, endorsements, premium
  tolerance, plan). It then issues the policy idempotently: a re-delivered `QUOTE_BOUND` reports `ALREADY_ISSUED`.
- The whole journey shares one `trace_id`: `GET /api/v1/traces/{trace_id}` shows the runs, events and audit entries.
- Runtime additions: `interim_actions` run on both governance routes (only tools marked `safe_before_approval`,
  e.g. routing a submission to the underwriter queue), and `on_executed` completes outputs with values only known
  after execution (quote and policy numbers), including after a HITL approval.

Try it (seeded DB, server running):

```bash
curl -s localhost:8000/api/v1/leads/by-lead-number/LEAD-200001 | jq .id      # HOT_LEAD (see the seed manifest)
curl -s -XPOST localhost:8000/api/v1/agents/agent_10_lead_qualification/run -H 'content-type: application/json' \
     -d '{"input": {"lead_id": "<id>"}}' | jq .output.lead_tier
```

## Servicing & retention value chain (Phase 4)

```
POST /customers/{id}/messages ──CUSTOMER_MESSAGE_RECEIVED──▶ Agent 5 Customer Service
        routine endorsement ──▶ policy + premium + billing + documents updated (ENDORSEMENT_PROCESSED)
        outside self-service ──▶ HITL (specialist / underwriter) carrying the ready-to-run endorsement
        billing ──▶ grace extension / payment link / fee waiver (SV-BIL), exceptions to a specialist
        complaint / cancel threat ──▶ immediate acknowledgement + HIGH/URGENT HITL (retention on cancel risk)
        life event ──LIFE_EVENT_DETECTED──▶ Agent 4 Cross-sell ──▶ gaps, priced products, bundles, campaign
        new loss ──LOSS_REPORTED──▶ Agent 6 FNOL (Phase 5)
POST /customers/{id}/life-events ──LIFE_EVENT_DETECTED──▶ Agent 4 (CRM / webhook source)
POST /renewals/sweep ──RENEWAL_WINDOW_REACHED (per policy, term, window)──▶ Agent 2 Renewal Recommendation
        LOW / MEDIUM ──▶ automated renewal notice scheduled for T-30 (sent inside T-30) with offers
        HIGH ──▶ notice suppressed; outreach HITL for a retention specialist, or a Supervisor when the
                 discretionary credit exceeds 10% (PC-CAT §5.2); approval applies the credit + sends the offer
```

- **Agent 5** classifies intent, sentiment and secondary signals, and verifies the requester before any account
  change (SV-END §2.1). Endorsements follow SV-END §2-§3: same-state address, mortgagee/lienholder, vehicle
  (≤ $100k, clean title, ≤ 5 vehicles), driver (21-75, clean record) and filed deductible options. Each change is
  re-rated on the rating engine and prorated; above $500 of extra premium, or on a past-due policy, it goes to a
  specialist. Every conversation becomes a service case with its transcript. The case and the CRM log are written
  as interim actions, so they exist even while a human review is pending.
- **Agent 4** derives gaps from life events and in-force coverage. Examples: an uninsured new home, no life cover
  with dependents, liability exposure (umbrella, including the 250/500 underlying prerequisite), gap coverage,
  valuables and business pursuits. It prices products with the real rating engine on an indicative profile and
  returns the assumptions. It also computes multi-policy bundle savings, bundles, propensity and queue rank. The
  campaign is idempotent per customer, gap set and week, so a re-detected event never contacts the customer twice.
- **Agent 2** uses an explainable additive churn score (every point is a named driver, PC-CAT §5.3). It is blended
  with the book's historical retention for the same rate band and line. The agent also produces a price-shock
  analysis and the PC-CAT §5.1 offers, then follows the T-90/T-60/T-30 cadence (PC-CAT §5.4).
- **Renewal sweep** (`app/agents/renewal_sweep.py`, also `python -m app.agents.renewal_sweep`) emits one event per
  policy, term and window, keyed by a dedupe key in the payload. Re-running it never double-scores or
  double-contacts anyone. It always delivers, even with auto-orchestration off, and supports `dry_run`.
- Runtime addition: `on_escalated` lets an agent complete an escalated output with values that exist only once
  the HITL task and interim records do (e.g. `outreach_task_id`, service case number).

Try it (seeded DB, server running; ids from the seed manifest):

```bash
curl -s -XPOST localhost:8000/api/v1/customers/<BILLING_GRACE_PERIOD customer>/messages \
     -H 'content-type: application/json' -d '{"message": "Can I get a little more time to pay my bill?"}' \
     | jq .output.payment_resolution_recommendation
curl -s -XPOST localhost:8000/api/v1/renewals/sweep -H 'content-type: application/json' -d '{"limit": 25}' \
     | jq '{emitted, by_window, by_tier, hitl_tasks}'
```

## Demo scenarios

The seeder plants named scenarios for every agent (printed after seeding, and returned in the manifest), e.g.
`HOT_LEAD`, `WILDFIRE_DECLINE_SUBMISSION`, `BOUND_QUOTE_MISMATCH`, `HIGH_CHURN_RENEWAL`, `LIFE_EVENT_CROSS_SELL`,
`BILLING_GRACE_PERIOD`, `STP_GLASS_CLAIM`, `FRAUD_RING_CLAIM`, `NICB_VIN_THEFT_CLAIM`. See
`apps/api/app/seed/generator.py::DEMO_SCENARIOS`.
