"""Agent catalog, implementation registry and event subscriptions (SPEC §2.2 value-chain orchestration)."""
from __future__ import annotations

from dataclasses import dataclass, field

import app.agents.tools  # noqa: F401  (register tools before agents are checked against them)
from app.agents.runtime.base import BaseInsuranceAgent
from app.agents.runtime.events import bus
from app.agents.runtime.tools import registry as tool_registry
from app.models.governance import PlatformEvent
from app.schemas.agents import AGENT_CONTRACTS
from app.schemas.enums import AgentId, EventType, StaffRole


@dataclass(frozen=True)
class AgentInfo:
    agent_id: AgentId
    name: str
    domain: str
    delivery_phase: int
    reviewer_role: StaffRole
    triggers: tuple[EventType, ...] = field(default_factory=tuple)


CATALOG: dict[AgentId, AgentInfo] = {a.agent_id: a for a in [
    AgentInfo(AgentId.POLICY_SETUP, "Policy Setup", "Acquisition", 3, StaffRole.UW_OPS, (EventType.QUOTE_BOUND,)),
    AgentInfo(AgentId.RENEWAL_RECOMMENDATION, "Renewal Recommendation", "Retention", 4, StaffRole.RETENTION_SPECIALIST,
              (EventType.RENEWAL_WINDOW_REACHED,)),
    AgentInfo(AgentId.QUOTE_RECOMMENDATION, "Quote Recommendation", "Acquisition", 3, StaffRole.UNDERWRITER,
              (EventType.RISK_APPROVED,)),
    AgentInfo(AgentId.UPSELL_CROSS_SELL, "Upsell & Cross-sell Advisor", "Retention", 4, StaffRole.SALES_REP,
              (EventType.LIFE_EVENT_DETECTED,)),
    AgentInfo(AgentId.CUSTOMER_SERVICE, "Customer Service", "Servicing", 4, StaffRole.SERVICE_SPECIALIST,
              (EventType.CUSTOMER_MESSAGE_RECEIVED,)),
    AgentInfo(AgentId.FNOL_INTAKE, "FNOL Intake", "Claims", 5, StaffRole.ADJUSTER, (EventType.LOSS_REPORTED,)),
    AgentInfo(AgentId.CLAIM_CATEGORIZATION, "Claim Categorization", "Claims", 5, StaffRole.ADJUSTER,
              (EventType.FRAUD_SCORED,)),
    AgentInfo(AgentId.FRAUD_RISK, "Fraud/Risk Assessment", "Claims", 5, StaffRole.SIU_INVESTIGATOR,
              (EventType.CLAIM_REGISTERED,)),
    AgentInfo(AgentId.UNDERWRITING_ASSIST, "Underwriting Assist", "Acquisition", 3, StaffRole.UNDERWRITER,
              (EventType.SUBMISSION_RECEIVED,)),
    AgentInfo(AgentId.LEAD_QUALIFICATION, "Lead Qualification", "Acquisition", 3, StaffRole.SALES_REP,
              (EventType.LEAD_CAPTURED,)),
]}

_IMPLEMENTED: dict[str, BaseInsuranceAgent] = {}


def register_agent(cls: type[BaseInsuranceAgent] | None = None, *, enforce_contract: bool = True):
    """Class decorator: check the agent against its SPEC contract and make it reachable by events and the API.

    `enforce_contract=False` exists for runtime tests that exercise the loop with stand-in models.
    """
    def apply(c: type[BaseInsuranceAgent]) -> type[BaseInsuranceAgent]:
        aid = AgentId(c.agent_id)
        exp_in, exp_out = AGENT_CONTRACTS[aid]
        if enforce_contract and (c.input_model, c.output_model) != (exp_in, exp_out):
            raise TypeError(f"{c.__name__} must use {exp_in.__name__} -> {exp_out.__name__}")
        unknown = set(c.allowed_tools) - set(tool_registry.names())
        if unknown:
            raise TypeError(f"{c.__name__} allows unregistered tools {sorted(unknown)}")
        _IMPLEMENTED[str(c.agent_id)] = c()
        return c

    return apply(cls) if cls is not None else apply


def unregister_agent(agent_id: str) -> None:
    _IMPLEMENTED.pop(str(agent_id), None)


def restore_agent(agent_id: str, agent: BaseInsuranceAgent) -> None:
    """Re-install a previously registered agent instance (used by tests that temporarily swap agents)."""
    _IMPLEMENTED[str(agent_id)] = agent


def get_agent(agent_id: str) -> BaseInsuranceAgent | None:
    return _IMPLEMENTED.get(str(agent_id))


def implemented() -> list[str]:
    return sorted(_IMPLEMENTED)


# ---------------------------------------------------------------- event -> agent input builders
def _entity(key: str):
    return lambda ev: {key: ev.entity_id} if ev.entity_id else None


def _risk_approved(ev: PlatformEvent):
    return {"submission_id": ev.entity_id, "uw_decision_id": ev.payload.get("uw_decision_id")} if ev.entity_id else None


def _quote_bound(ev: PlatformEvent):
    if not ev.entity_id:
        return None
    data = {"quote_id": ev.entity_id}
    if ev.payload.get("payment_plan"):
        data["payment_plan"] = ev.payload["payment_plan"]
    return data


def _customer_message(ev: PlatformEvent):
    p = ev.payload
    if not p.get("message"):
        return None
    return {"customer_id": p.get("customer_id") or ev.entity_id, "policy_number": p.get("policy_number"),
            "channel": p.get("channel", "WEB_CHAT"), "message": p["message"], "conversation_id": p.get("conversation_id")}


def _life_event(ev: PlatformEvent):
    return {"customer_id": ev.entity_id, "trigger_event": "LIFE_EVENT",
            "life_events": ev.payload.get("life_events", []), "context": ev.payload.get("context")} if ev.entity_id else None


def _renewal(ev: PlatformEvent):
    return {"policy_id": ev.entity_id, "sweep_window": ev.payload.get("sweep_window", "T-90")} if ev.entity_id else None


def _loss_reported(ev: PlatformEvent):
    p = ev.payload
    if not p.get("raw_input"):
        return None
    return {k: p[k] for k in ("policy_number", "channel", "raw_input", "claimant_name", "claimant_contact", "attachments")
            if k in p}


def _fraud_scored(ev: PlatformEvent):
    p = ev.payload
    return {"claim_id": ev.entity_id, "fraud_score": p.get("fraud_score"),
            "fraud_risk_classification": p.get("fraud_risk_classification")} if ev.entity_id else None


SUBSCRIPTIONS = [
    (EventType.LEAD_CAPTURED, AgentId.LEAD_QUALIFICATION, _entity("lead_id"), "score and route new leads"),
    (EventType.SUBMISSION_RECEIVED, AgentId.UNDERWRITING_ASSIST, _entity("submission_id"), "triage submissions"),
    (EventType.RISK_APPROVED, AgentId.QUOTE_RECOMMENDATION, _risk_approved, "build quote packages for approved risks"),
    (EventType.QUOTE_BOUND, AgentId.POLICY_SETUP, _quote_bound, "issue the policy for a bound quote"),
    (EventType.CUSTOMER_MESSAGE_RECEIVED, AgentId.CUSTOMER_SERVICE, _customer_message, "answer customer messages"),
    (EventType.LIFE_EVENT_DETECTED, AgentId.UPSELL_CROSS_SELL, _life_event, "recommend coverage after life events"),
    (EventType.RENEWAL_WINDOW_REACHED, AgentId.RENEWAL_RECOMMENDATION, _renewal, "renewal sweep at T-90"),
    (EventType.LOSS_REPORTED, AgentId.FNOL_INTAKE, _loss_reported, "structure first notice of loss"),
    (EventType.CLAIM_REGISTERED, AgentId.FRAUD_RISK, _entity("claim_id"), "score new claims for fraud"),
    (EventType.FRAUD_SCORED, AgentId.CLAIM_CATEGORIZATION, _fraud_scored, "categorize and route scored claims"),
]
for _event, _agent, _builder, _desc in SUBSCRIPTIONS:
    bus.subscribe(_event, _agent, _builder, _desc)
