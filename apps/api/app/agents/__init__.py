"""Agent runtime (Phase 2) and agent implementations (Phases 3-5).

Importing `app.agents` registers the tools, the event subscriptions and every implemented agent.
"""
from app.agents import registry, tools  # noqa: F401
from app.agents import (  # noqa: F401  (Phase 3: acquisition value chain)
    lead_qualification,
    policy_setup,
    quote_recommendation,
    underwriting_assist,
)
from app.agents import (  # noqa: F401  (Phase 4: servicing & retention)
    customer_service,
    renewal_recommendation,
    upsell_cross_sell,
)
