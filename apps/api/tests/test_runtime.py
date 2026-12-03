"""Phase 2: governed agent runtime - LangGraph loop, tools, HITL, event bus, audit chain, PII, LLM, retrieval."""
from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text

from app import models as m
from app.agents import registry
from app.agents.runtime import audit
from app.agents.runtime.base import AgentRunError
from app.agents.runtime.events import bus
from app.agents.runtime.llm import (
    AnthropicLLM, GeminiLLM, LLMTask, MockLLM, OpenAILLM, StructuredLLM, build_client, inline_refs,
)
from app.agents.runtime.pii import PIIMaskingFilter, mask_pii
from app.agents.runtime.tools import ToolContext, ToolPermissionError, registry as tools
from app.config import Settings
from app.db import get_sessionmaker
from app.knowledge.retriever import embed, retrieve, tokenize
from app.schemas.enums import AgentId, AgentRunStatus, EventStatus, HITLStatus, StaffRole
from tests.runtime_agents import FollowerAgent, ProbeAgent, Summary

API = "/api/v1"
PROBE, FOLLOW = AgentId.LEAD_QUALIFICATION.value, AgentId.UNDERWRITING_ASSIST.value


@pytest.fixture
def agents(seeded):
    # The probes borrow real agent ids: stash the production agents and put them back afterwards.
    saved = {aid: registry.get_agent(aid) for aid in (PROBE, FOLLOW)}
    registry.register_agent(ProbeAgent, enforce_contract=False)
    registry.register_agent(FollowerAgent, enforce_contract=False)
    yield registry.get_agent(PROBE)
    for aid, agent in saved.items():
        registry.unregister_agent(aid)
        if agent is not None:
            registry.restore_agent(aid, agent)
    bus.auto_orchestration, bus.mode = True, "inline"


def key() -> str:
    return f"probe-{uuid.uuid4().hex[:12]}"


async def a_customer(session) -> m.Customer:
    return (await session.execute(select(m.Customer).order_by(m.Customer.customer_number).limit(1))).scalar_one()


async def staff(session, role: StaffRole) -> m.StaffMember:
    return (await session.execute(select(m.StaffMember).where(m.StaffMember.role == role, m.StaffMember.active.is_(True))
                                  .limit(1))).scalar_one()


async def notifications(session, k: str) -> int:
    return (await session.execute(select(func.count()).select_from(m.Notification)
                                  .where(m.Notification.idempotency_key == k))).scalar_one()


# ============================================================== governed run: autonomous path
async def test_autonomous_run_executes_actions_and_audits(agents, session):
    cust = await a_customer(session)
    k = key()
    res = await agents.run({"customer_id": cust.id, "notify_key": k, "bogus_citation": True})
    assert res.requires_human_approval is False and res.hitl_task_id is None
    assert res.output.customer_number == cust.customer_number
    assert res.citations and all(c.startswith(("UW-", "SV-", "PW-", "CL-", "PC-", "GOV-")) for c in res.citations)
    assert "UW-XX §9.9 Does Not Exist" not in res.citations  # unknown citation dropped by the validator
    assert [t.tool_name for t in res.tools_called] == ["get_customer_profile", "retrieve_guidelines", "send_notification"]

    async with get_sessionmaker()() as s:
        run = await s.get(m.AgentRun, res.run_id)
        assert run.status is AgentRunStatus.COMPLETED and run.llm_provider == "mock" and run.prompt_tokens > 0
        assert run.output_payload["executed_actions"][0]["tool"] == "send_notification"
        assert any("dropped unknown citations" in w for w in run.output_payload["warnings"])
        assert await notifications(s, k) == 1
        entry = (await s.execute(select(m.AgentAuditLog).where(m.AgentAuditLog.run_id == res.run_id))).scalar_one()
        assert entry.action == "RUN_COMPLETED" and entry.confidence_score == pytest.approx(0.95)
        assert entry.latency_ms is not None and len(entry.tools_called) == 3
        # PII is masked in the ledger but kept in the system of record
        dumped = json.dumps(entry.tools_called) + json.dumps(entry.output)
        assert cust.email not in dumped and cust.phone not in dumped
        assert entry.inputs["input"]["customer_id"] == cust.id  # identifiers are not masked


async def test_idempotent_run_returns_stored_result(agents, session):
    cust = await a_customer(session)
    k, idem = key(), f"idem-{uuid.uuid4()}"
    first = await agents.run({"customer_id": cust.id, "notify_key": k}, idempotency_key=idem)
    second = await agents.run({"customer_id": cust.id, "notify_key": k}, idempotency_key=idem)
    assert second.run_id == first.run_id and second.output == first.output
    async with get_sessionmaker()() as s:
        n = (await s.execute(select(func.count()).select_from(m.AgentRun).where(m.AgentRun.idempotency_key == idem))).scalar_one()
        assert n == 1 and await notifications(s, k) == 1


# ============================================================== governance gate -> HITL
async def test_low_confidence_escalates_without_side_effects(agents, session, client):
    cust = await a_customer(session)
    k = key()
    res = await agents.run({"customer_id": cust.id, "notify_key": k, "confidence": 0.62})
    assert res.requires_human_approval and res.hitl_task_id
    assert "below threshold 0.80" in res.escalation_reason
    async with get_sessionmaker()() as s:
        assert await notifications(s, k) == 0  # GOV-AUTH §2.1: nothing executed while pending
        task = await s.get(m.HITLTask, res.hitl_task_id)
        run = await s.get(m.AgentRun, res.run_id)
        assert task.status is HITLStatus.PENDING and task.assigned_role is StaffRole.SALES_REP
        assert task.proposed_action["actions"][0]["tool"] == "send_notification" and task.sla_due_at is not None
        assert run.status is AgentRunStatus.PENDING_APPROVAL and run.hitl_task_id == task.id
        created = (await s.execute(select(m.PlatformEvent).where(m.PlatformEvent.entity_id == task.id))).scalar_one()
        assert created.event_type == "HITL_TASK_CREATED" and created.status is EventStatus.PROCESSED
        adjuster, rep = await staff(s, StaffRole.ADJUSTER), await staff(s, StaffRole.SALES_REP)

    queue = (await client.get(f"{API}/hitl/queue", params={"assigned_role": "SALES_REP"})).json()
    assert any(t["id"] == task.id for t in queue["items"])

    r = await client.post(f"{API}/hitl-tasks/{task.id}/resolve", json={"decision": "APPROVED", "reviewer_id": adjuster.id})
    assert r.status_code == 403  # wrong role
    r = await client.post(f"{API}/hitl-tasks/{task.task_number}/resolve",
                          json={"decision": "APPROVED", "reviewer_id": rep.id, "feedback": "looks right"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["task"]["status"] == "APPROVED" and body["resume_run_id"]
    assert body["executed_actions"][0]["tool"] == "send_notification"
    r = await client.post(f"{API}/hitl-tasks/{task.id}/resolve", json={"decision": "REJECTED", "reviewer_id": rep.id})
    assert r.status_code == 409  # already resolved

    async with get_sessionmaker()() as s:
        assert await notifications(s, k) == 1
        resumed = await s.get(m.AgentRun, body["resume_run_id"])
        assert resumed.parent_run_id == res.run_id and resumed.trace_id == res.trace_id
        assert (await s.get(m.AgentRun, res.run_id)).status is AgentRunStatus.COMPLETED
        actions = (await s.execute(select(m.AgentAuditLog.action, m.AgentAuditLog.actor).where(
            m.AgentAuditLog.trace_id == res.trace_id).order_by(m.AgentAuditLog.sequence_no))).all()
        assert [a for a, _ in actions] == ["RUN_ESCALATED", "HITL_RESOLVED", "ACTIONS_EXECUTED"]
        assert actions[1][1] == rep.id  # human decision attributed to the reviewer

    trace = (await client.get(f"{API}/traces/{res.trace_id}")).json()
    assert len(trace["runs"]) == 2 and len(trace["audit"]) == 3
    assert {e["event_type"] for e in trace["events"]} >= {"HITL_TASK_CREATED", "HITL_TASK_RESOLVED"}
    fb = (await client.get(f"{API}/hitl/feedback", params={"agent_id": PROBE})).json()
    assert any(x["feedback"] == "looks right" and x["decision"] == "APPROVED" for x in fb)


async def test_rejected_and_modified_decisions(agents, session):
    from app.agents.runtime import hitl

    cust = await a_customer(session)
    rep = await staff(session, StaffRole.SALES_REP)
    sup = await staff(session, StaffRole.SUPERVISOR)

    k1 = key()
    r1 = await agents.run({"customer_id": cust.id, "notify_key": k1, "explicit_escalation": True})
    assert r1.escalation_reason == "probe asked for review"
    res = await hitl.resolve(r1.hitl_task_id, decision=HITLStatus.REJECTED, reviewer_id=rep.id, feedback="not now")
    assert res.resume_run_id is None
    async with get_sessionmaker()() as s:
        assert (await s.get(m.AgentRun, r1.run_id)).status is AgentRunStatus.REJECTED
        assert await notifications(s, k1) == 0

    k2, k3 = key(), key()
    r2 = await agents.run({"customer_id": cust.id, "notify_key": k2, "confidence": 0.5})
    with pytest.raises(hitl.HITLError):
        await hitl.resolve(r2.hitl_task_id, decision=HITLStatus.MODIFIED, reviewer_id=sup.id)
    task = (await session.get(m.HITLTask, r2.hitl_task_id))
    changed = [dict(task.proposed_action["actions"][0])]
    changed[0]["arguments"] = {**changed[0]["arguments"], "idempotency_key": k3, "subject": "Edited by supervisor"}
    res = await hitl.resolve(r2.hitl_task_id, decision=HITLStatus.MODIFIED, reviewer_id=sup.id,  # supervisor may act
                             feedback="softer subject", modified_payload={"actions": changed})
    assert res.task.status is HITLStatus.MODIFIED and res.task.final_payload["actions"][0]["arguments"]["idempotency_key"] == k3
    async with get_sessionmaker()() as s:
        assert await notifications(s, k2) == 0 and await notifications(s, k3) == 1


async def test_financial_impact_routes_to_human(agents, session):
    cust = await a_customer(session)
    res = await agents.run({"customer_id": cust.id, "notify_key": key(), "payment_amount": 30_000})
    assert res.requires_human_approval and "GOV-AUTH §2.3" in res.escalation_reason
    async with get_sessionmaker()() as s:
        task = await s.get(m.HITLTask, res.hitl_task_id)
        assert task.task_type == "HIGH_FINANCIAL_IMPACT" and task.financial_impact == 30_000 and task.priority == "HIGH"


# ============================================================== tool governance & failures
@pytest.mark.parametrize("misbehave, message", [
    ("side_effect_in_analyze", "only run after the governance gate"),
    ("forbidden_tool", "not permitted to call 'rate_premium'"),
    ("crash", "boom"),
])
async def test_failures_are_recorded_and_rolled_back(agents, session, misbehave, message):
    cust = await a_customer(session)
    with pytest.raises(AgentRunError, match=message) as err:
        await agents.run({"customer_id": cust.id, "notify_key": key(), "misbehave": misbehave})
    async with get_sessionmaker()() as s:
        run = await s.get(m.AgentRun, err.value.run_id)
        assert run.status is AgentRunStatus.FAILED and message in run.error
        assert await notifications(s, "never-sent-01") == 0
        entry = (await s.execute(select(m.AgentAuditLog).where(m.AgentAuditLog.run_id == run.id))).scalar_one()
        assert entry.action == "RUN_FAILED"


async def test_tool_registry_validates_and_records(session):
    ctx = ToolContext(session, trace_id="t", agent_id="test", allowed_tools=frozenset({"get_policy"}))
    with pytest.raises(ToolPermissionError):
        await ctx.call("screen_watchlist", entity_type="PHONE", value="312-555-0100")
    with pytest.raises(Exception):
        await ctx.call("get_policy")  # neither id nor number
    pol = (await session.execute(select(m.Policy).limit(1))).scalar_one()
    out = await ctx.call("get_policy", policy_number=pol.policy_number)
    assert out.id == pol.id
    assert [r.success for r in ctx.records] == [False, True]  # permission errors happen before the record
    descriptors = {d["name"]: d for d in tools.list_tools()}
    assert descriptors["send_notification"]["annotations"]["requiresApproval"] is True
    assert descriptors["retrieve_guidelines"]["annotations"]["readOnlyHint"] is True
    assert "properties" in descriptors["rate_premium"]["inputSchema"]


async def test_communication_tools_are_idempotent(session):
    cust = await a_customer(session)
    ctx = ToolContext(session, trace_id="t", agent_id="test", phase="act")
    k = key()
    a = await ctx.call("send_notification", idempotency_key=k, channel="SMS", template="T", recipient=cust.phone, body="hi")
    b = await ctx.call("send_notification", idempotency_key=k, channel="SMS", template="T", recipient=cust.phone, body="hi")
    assert (a.duplicate, b.duplicate) == (False, True) and a.notification.id == b.notification.id
    i1 = await ctx.call("log_crm_interaction", idempotency_key=k, channel="SMS", direction="OUTBOUND",
                        interaction_type="INQUIRY", subject="s", content="c", customer_id=cust.id)
    i2 = await ctx.call("log_crm_interaction", idempotency_key=k, channel="SMS", direction="OUTBOUND",
                        interaction_type="INQUIRY", subject="s", content="c", customer_id=cust.id)
    assert (i1.duplicate, i2.duplicate) == (False, True)
    await session.rollback()


# ============================================================== event bus / orchestration
async def test_event_chain_and_redelivery_idempotency(agents, session, client):
    cust = await a_customer(session)
    sub = (await session.execute(select(m.Submission).limit(1))).scalar_one()
    # LEAD_CAPTURED -> probe (lead slot) -> emits SUBMISSION_RECEIVED -> follower (underwriting slot)
    r = await client.post(f"{API}/events", json={"event_type": "LEAD_CAPTURED", "entity_type": "lead",
                                                  "entity_id": cust.id, "payload": {}})
    assert r.status_code == 201
    ev = r.json()
    assert ev["status"] == "FAILED"  # lead builder passes lead_id; probe needs customer_id -> recorded, not lost
    assert ev["dispatch_log"][0]["status"] == "FAILED"

    first = await agents.run({"customer_id": cust.id, "notify_key": key(), "emit_submission_id": sub.id})
    async with get_sessionmaker()() as s:
        emitted = (await s.execute(select(m.PlatformEvent).where(m.PlatformEvent.id == first.emitted_events[0]))).scalar_one()
        assert emitted.event_type == "SUBMISSION_RECEIVED" and emitted.status is EventStatus.PROCESSED
        log = emitted.dispatch_log
        assert log[0]["agent_id"] == FOLLOW and log[0]["status"] == "DELIVERED"
        follower_run = await s.get(m.AgentRun, log[0]["run_id"])
        assert follower_run.parent_run_id == first.run_id and follower_run.trace_id == first.trace_id
        assert follower_run.trigger == "event:SUBMISSION_RECEIVED"

    again = await bus.dispatch_one(emitted.id)  # already processed: no-op
    assert again.status is EventStatus.PROCESSED
    async with get_sessionmaker()() as s:
        await s.execute(text("UPDATE platform_events SET status='EMITTED' WHERE id=:i"), {"i": emitted.id})
        await s.commit()
    redelivered = await bus.dispatch_one(emitted.id)  # forced re-delivery hits the run idempotency key
    assert redelivered.dispatch_log[-1]["run_id"] == log[0]["run_id"]
    async with get_sessionmaker()() as s:
        n = (await s.execute(select(func.count()).select_from(m.AgentRun).where(
            m.AgentRun.agent_id == FOLLOW, m.AgentRun.idempotency_key == f"{emitted.id}:{FOLLOW}"))).scalar_one()
        assert n == 1


async def test_auto_orchestration_toggle_and_replay(agents, session, client):
    sub = (await session.execute(select(m.Submission).limit(1))).scalar_one()
    r = await client.put(f"{API}/orchestration/mode", json={"auto_orchestration": False})
    assert r.json()["auto_orchestration"] is False
    assert any(x["event_type"] == "CLAIM_REGISTERED" for x in r.json()["subscriptions"])
    ev = (await client.post(f"{API}/events", json={"event_type": "SUBMISSION_RECEIVED", "entity_type": "submission",
                                                    "entity_id": sub.id})).json()
    assert ev["status"] == "EMITTED"
    await client.put(f"{API}/orchestration/mode", json={"auto_orchestration": True})
    assert (await client.post(f"{API}/orchestration/replay")).json()["dispatched"] >= 1
    ev2 = (await client.get(f"{API}/events/{ev['id']}")).json()
    assert ev2["status"] in ("PROCESSED", "FAILED") and ev2["dispatch_log"]
    assert any(e["status"] == "DELIVERED" for e in ev2["dispatch_log"] if e["agent_id"] == FOLLOW)


async def test_background_dispatch_mode(agents, session):
    sub = (await session.execute(select(m.Submission).offset(1).limit(1))).scalar_one()
    bus.mode = "background"
    async with get_sessionmaker()() as s:
        ev = await bus.emit(s, "SUBMISSION_RECEIVED", source="test", trace_id=str(uuid.uuid4()), entity_type="submission",
                            entity_id=sub.id)
        await s.commit()
    await bus.dispatch([ev.id])
    await bus.drain()
    async with get_sessionmaker()() as s:
        assert (await s.get(m.PlatformEvent, ev.id)).status is EventStatus.PROCESSED


async def test_unimplemented_subscriber_is_skipped(seeded):
    async with get_sessionmaker()() as s:
        ev = await bus.emit(s, "CLAIM_REGISTERED", source="test", trace_id=str(uuid.uuid4()), entity_type="claim",
                            entity_id=str(uuid.uuid4()))
        await s.commit()
    out = await bus.dispatch_one(ev.id)
    assert out.status is EventStatus.PROCESSED
    assert out.dispatch_log == [{**out.dispatch_log[0], "agent_id": AgentId.FRAUD_RISK.value, "status": "SKIPPED"}]


# ============================================================== audit ledger
async def test_audit_chain_verifies_and_detects_tampering(agents, session, client):
    cust = await a_customer(session)
    await agents.run({"customer_id": cust.id, "notify_key": key()})
    report = (await client.get(f"{API}/audit-logs/verify")).json()
    assert report["valid"] and report["entries_checked"] >= 1

    async with get_sessionmaker()() as s:
        target = (await s.execute(select(m.AgentAuditLog).order_by(m.AgentAuditLog.sequence_no).limit(1))).scalar_one()
        original = target.confidence_score
        await s.execute(text("UPDATE agent_audit_logs SET confidence_score = 0.99 WHERE id = :i"), {"i": target.id})
        await s.commit()
    try:
        async with get_sessionmaker()() as s:
            broken = await audit.verify_chain(s)
        assert not broken.valid and broken.first_invalid_sequence == target.sequence_no
        assert "entry_hash" in broken.reason
    finally:
        async with get_sessionmaker()() as s:
            await s.execute(text("UPDATE agent_audit_logs SET confidence_score = :c WHERE id = :i"),
                            {"c": original, "i": target.id})
            await s.commit()
    async with get_sessionmaker()() as s:
        assert (await audit.verify_chain(s)).valid


async def test_audit_rows_are_immutable_through_the_orm(agents, session):
    cust = await a_customer(session)
    res = await agents.run({"customer_id": cust.id, "notify_key": key()})
    async with get_sessionmaker()() as s:
        row = (await s.execute(select(m.AgentAuditLog).where(m.AgentAuditLog.run_id == res.run_id))).scalar_one()
        row.output = {"rewritten": True}
        with pytest.raises(audit.AuditImmutableError):
            await s.flush()
        await s.rollback()
        row = (await s.execute(select(m.AgentAuditLog).where(m.AgentAuditLog.run_id == res.run_id))).scalar_one()
        await s.delete(row)
        with pytest.raises(audit.AuditImmutableError):
            await s.flush()
        await s.rollback()


# ============================================================== PII
def test_pii_masking():
    masked = mask_pii({
        "email": "jane.doe@example.com", "phone": "(312) 555-0142", "date_of_birth": "1984-05-06",
        "ssn": "123-45-6789", "first_name": "Jane", "address_line1": "12 Elm St",
        "customer_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "policy_number": "PA-IL-0000437",
        "notes": "call me at 312-555-0199 or jane@x.io; card 4111 1111 1111 1111",
        "nested": [{"phone": "3125550100"}], "premium": 1234.5,
    })
    assert masked["email"] == "j***@example.com" and masked["phone"] == "***-***-0142"
    assert masked["date_of_birth"] == "1984-**-**" and masked["ssn"] == "***REDACTED***"
    assert masked["first_name"] == "J***" and masked["address_line1"] == "***REDACTED***"
    assert masked["customer_id"].startswith("0f8fad5b") and masked["policy_number"] == "PA-IL-0000437"
    assert masked["notes"] == "call me at [PHONE] or [EMAIL]; card [CARD]"
    assert masked["nested"][0]["phone"] == "***-***-0100" and masked["premium"] == 1234.5


def test_pii_log_filter():
    import logging

    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "contact %s", ("bob@corp.com",), None)
    PIIMaskingFilter().filter(rec)
    assert rec.getMessage() == "contact [EMAIL]"


# ============================================================== LLM layer
def _task():
    return LLMTask(name="t", system="sys", prompt="Summarise", output_model=Summary,
                   mock=lambda: Summary(summary="deterministic"))


async def test_mock_llm_is_default_and_deterministic():
    assert isinstance(build_client(Settings(_env_file=None)), MockLLM)
    llm = StructuredLLM(MockLLM())
    a, b = await llm.generate(_task()), await llm.generate(_task())
    assert a.output == b.output == Summary(summary="deterministic") and not a.fallback_used and a.provider == "mock"


def test_provider_resolution():
    st = Settings(_env_file=None, gemini_api_key="g", openai_api_key="o")
    assert isinstance(build_client(st), OpenAILLM)
    assert isinstance(build_client(Settings(_env_file=None, gemini_api_key="g")), GeminiLLM)
    assert isinstance(build_client(Settings(_env_file=None, llm_provider="gemini", gemini_api_key="g", openai_api_key="o")), GeminiLLM)
    assert isinstance(build_client(Settings(_env_file=None, anthropic_api_key="a")), AnthropicLLM)
    assert isinstance(build_client(Settings(_env_file=None, llm_provider="openai")), MockLLM)  # no key -> offline


def test_inline_refs_removes_defs():
    from app.schemas.agents import FNOLOutput

    schema = inline_refs(FNOLOutput.model_json_schema())
    assert "$defs" not in json.dumps(schema) and "$ref" not in json.dumps(schema)


async def test_openai_validation_repair_and_fallback():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        assert body["response_format"]["type"] == "json_schema"
        content = '{"wrong": 1}' if len(calls) == 1 else '{"summary": "live answer"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                         "usage": {"prompt_tokens": 11, "completion_tokens": 7}})

    llm = StructuredLLM(OpenAILLM("k", "gpt-test", 5, transport=httpx.MockTransport(handler)))
    res = await llm.generate(_task())
    assert res.output.summary == "live answer" and res.attempts == 2 and not res.fallback_used
    assert "did not match the required JSON schema" in calls[1]["messages"][1]["content"]

    def broken(request):
        return httpx.Response(500, text="upstream down")

    res = await StructuredLLM(OpenAILLM("k", "m", 5, transport=httpx.MockTransport(broken))).generate(_task())
    assert res.fallback_used and res.output.summary == "deterministic" and "HTTP 500" in res.errors[0]


async def test_gemini_structured_output():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["x-goog-api-key"] == "gk"
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"summary": "gemini"}'}]}}],
                                         "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}})

    res = await StructuredLLM(GeminiLLM("gk", "gemini-test", 5, transport=httpx.MockTransport(handler))).generate(_task())
    assert res.output.summary == "gemini" and res.prompt_tokens == 5 and res.provider == "gemini"


async def test_anthropic_structured_output_via_sdk():
    import anthropic
    import httpx2

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["headers"] = request.headers
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": '{"summary": "claude"}'}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 21, "output_tokens": 9}})

    client = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    res = await StructuredLLM(AnthropicLLM("ak", "claude-opus-5-5", 5, http_client=client)).generate(_task())
    assert res.output.summary == "claude" and (res.prompt_tokens, res.completion_tokens) == (21, 9)
    assert seen["body"]["output_config"]["format"]["type"] == "json_schema"
    assert seen["body"]["model"] == "claude-opus-5-5" and seen["body"]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen["headers"]["anthropic-beta"]


async def test_agent_run_records_llm_fallback(agents, session):
    from app.agents.runtime import llm as llm_mod

    def broken(request):
        return httpx.Response(503, text="unavailable")

    llm_mod.set_llm(StructuredLLM(OpenAILLM("k", "gpt-test", 5, transport=httpx.MockTransport(broken))))
    try:
        cust = await a_customer(session)
        res = await agents.run({"customer_id": cust.id, "notify_key": key()})
    finally:
        llm_mod.set_llm(None)
    async with get_sessionmaker()() as s:
        run = await s.get(m.AgentRun, res.run_id)
        assert run.llm_fallback_used and run.llm_provider == "openai" and run.status is AgentRunStatus.COMPLETED


# ============================================================== retrieval
@pytest.mark.parametrize("query, expected", [
    ("dwelling vacant 90 days", "UW-HO §5.2"),
    ("customer wants to waive late fee", "SV-BIL §4.3"),
    ("prior insurance lapse 45 days", "UW-PA §3.4"),
    ("claim payment over 25000 needs approval", "GOV-AUTH §2.3"),
    ("wildfire zone homeowners", "UW-HO §4.1"),
    ("fraud ring shared phone number", "CL-SIU §3.4"),
    ("retention discount above 10 percent", "PC-CAT §5.2"),
    ("DUI conviction last 3 years", "UW-PA §3.3"),
    ("windshield chip repair claim", "CL-STP §2.1"),
])
async def test_hybrid_retrieval_finds_the_right_section(session, query, expected):
    hits = await retrieve(session, query, k=3)
    assert any(h.citation.startswith(expected + " ") for h in hits), [h.citation for h in hits]
    assert hits == sorted(hits, key=lambda h: (-h.score, h.citation))


async def test_retrieval_filters_and_embeddings(session, client):
    hits = await retrieve(session, "vacancy", k=10, doc_codes=["UW-HO"])
    assert hits and {h.doc_code for h in hits} == {"UW-HO"}
    hits = await retrieve(session, "fee waiver", k=10, category="SERVICING_RULES")
    assert hits and all(h.doc_code.startswith("SV-") for h in hits)
    missing = (await session.execute(select(func.count()).select_from(m.KBChunk).where(m.KBChunk.embedding.is_(None)))).scalar_one()
    assert missing == 0
    v = embed("dwelling vacancy")
    assert len(v) == 384 and abs(sum(x * x for x in v) - 1) < 1e-3 and embed("dwelling vacancy") == v
    assert tokenize("Vacant house") == tokenize("unoccupied dwelling")
    r = await client.get(f"{API}/knowledge/retrieve", params={"q": "late fee waiver", "k": 2})
    assert r.status_code == 200 and len(r.json()) == 2 and r.json()[0]["citation"].startswith("SV-BIL")


# ============================================================== API surface
async def test_runtime_api_surface(agents, client):
    catalog = (await client.get(f"{API}/agents")).json()
    assert len(catalog) == 10
    by_id = {a["agent_id"]: a for a in catalog}
    assert by_id[PROBE]["implemented"] and not by_id[AgentId.FNOL_INTAKE.value]["implemented"]
    assert by_id[AgentId.FNOL_INTAKE.value]["triggers"] == ["LOSS_REPORTED"]

    r = await client.post(f"{API}/agents/{AgentId.FNOL_INTAKE.value}/run", json={"input": {}})
    assert r.status_code == 501
    assert (await client.post(f"{API}/agents/agent_99/run", json={"input": {}})).status_code == 404
    assert (await client.post(f"{API}/agents/{PROBE}/run", json={"input": {"nope": 1}})).status_code == 422

    names = {t["name"] for t in (await client.get(f"{API}/tools")).json()["tools"]}
    assert {"retrieve_guidelines", "send_notification", "screen_watchlist"} <= names
    r = await client.post(f"{API}/tools/screen_watchlist/call", json={"entity_type": "PHONE", "value": "000-000-0000"})
    assert r.status_code == 200 and r.json()["content"]["matches"] == []
    assert (await client.post(f"{API}/tools/send_notification/call", json={})).status_code == 403
    assert (await client.post(f"{API}/tools/get_policy/call", json={"policy_number": "NOPE"})).status_code == 404

    metrics = (await client.get(f"{API}/observability/metrics")).json()
    assert metrics["llm"]["provider"] == "mock"
    probe = next(a for a in metrics["agents"] if a["agent_id"] == PROBE)
    assert probe["runs"] >= 1 and 0 <= probe["escalation_rate"] <= 1
    cfg = (await client.get(f"{API}/system/config")).json()
    assert cfg["llm_mode"] == "MOCK"
