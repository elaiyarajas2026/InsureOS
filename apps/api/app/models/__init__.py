"""All ORM models (import here so Base.metadata is complete)."""
from app.models.acquisition import CompetitorBenchmark, Lead, Product, Quote, Submission, UnderwritingDecision
from app.models.claims import Claim, FraudAlert, SIUCase, SIUWatchlistEntry
from app.models.crm import CRMInteraction, Notification, ServiceCase
from app.models.governance import AgentAuditLog, AgentRun, HITLTask, IdSequence, PlatformEvent
from app.models.knowledge import KBChunk, KBDocument
from app.models.party import Customer, ServiceProvider, StaffMember
from app.models.policy import BillingAccount, BillingInstallment, BillingTransaction, Policy, RenewalOutcome

__all__ = [
    "AgentAuditLog", "AgentRun", "BillingAccount", "BillingInstallment", "BillingTransaction",
    "CRMInteraction", "Claim", "CompetitorBenchmark", "Customer", "FraudAlert", "HITLTask",
    "IdSequence", "KBChunk", "KBDocument", "Lead", "Notification", "PlatformEvent", "Policy",
    "Product", "Quote", "RenewalOutcome", "SIUCase", "SIUWatchlistEntry", "ServiceCase",
    "ServiceProvider", "StaffMember", "Submission", "UnderwritingDecision",
]
