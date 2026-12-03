# InsureOS

Multi-agent insurance platform: 10 specialized AI agents across Lead-to-Bind, Servicing-to-Renewal and
FNOL-to-Settlement, running against an internal **Core Insurance Mock Engine**. See [SPEC.md](SPEC.md).

## Build status

| Phase | Scope | Status |
|---|---|---|
| 1 | Monorepo, DB schema, Pydantic contracts, Core Mock Engine APIs, RAG knowledge base, synthetic seeder | **Done** |
| 2 | Agent runtime, tool registry, event bus, audit ledger, HITL engine, RAG retriever | Next |
| 3 | Agents 10, 9, 3, 1 (acquisition & issuance) | — |
| 4 | Agents 5, 4, 2 (servicing, cross-sell, renewal) | — |
| 5 | Agents 6, 7, 8 (claims & fraud) | — |
| 6 | Next.js workbenches & E2E | — |

## Layout

```
apps/api/                 FastAPI + SQLAlchemy 2 (async) + Pydantic v2
  app/models/             28 tables: CRM, Policy Admin, Billing, Claims, SIU, governance, knowledge base
  app/schemas/            enums, per-LOB risk contracts, REST contracts, 10 agent I/O contracts
  app/core/               rules (KB-cited thresholds), product catalog, pricing engine, billing, numbering
  app/api/                generic typed CRUD factory + composite endpoints (Customer 360, pricing, KB search...)
  app/knowledge/          markdown -> cited chunks indexer (+ lexical search; vectors in Phase 2)
  app/seed/               deterministic synthetic data generator + CLI
  app/agents/             (Phase 2+)
  tests/                  57 tests (seed integrity, API, engines, contracts)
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

## Demo scenarios

The seeder plants named scenarios for every agent (printed after seeding, and returned in the manifest), e.g.
`HOT_LEAD`, `WILDFIRE_DECLINE_SUBMISSION`, `BOUND_QUOTE_MISMATCH`, `HIGH_CHURN_RENEWAL`, `LIFE_EVENT_CROSS_SELL`,
`BILLING_GRACE_PERIOD`, `STP_GLASS_CLAIM`, `FRAUD_RING_CLAIM`, `NICB_VIN_THEFT_CLAIM`. See
`apps/api/app/seed/generator.py::DEMO_SCENARIOS`.
