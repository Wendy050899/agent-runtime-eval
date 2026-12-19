from __future__ import annotations

from typing import Any

import pytest

from app.agents.llm import MockLLMClient
from app.agents.planner import PlannerOutput
from app.config import Settings
from app.domain.canonical import digest_json
from app.domain.enums import ApprovalStatus, RunState
from app.domain.errors import AgentRuntimeError
from app.domain.models import (
    AgentAction,
    BudgetOverrides,
    FaultSpec,
    LLMResponse,
    LLMUsage,
    RunCheckpoint,
    RunRequest,
    ToolCall,
)
from app.runtime.engine import RuntimeEngine
from app.runtime.factory import build_engine
from app.runtime.store import RuntimeStore
from app.tools.registry import build_idempotency_key
from tests.conftest import POLICY_V1, POLICY_V2_BAD, make_close_request, make_refund_request


class ScriptedPlanner:
    """Test double that emits a fixed list of actions, allowing proof of runtime-side guards."""

    def __init__(self, actions: list[AgentAction], prompt_version: str = "scripted") -> None:
        self.actions = actions
        self.calls = 0
        self.llm = MockLLMClient()
        self.prompt_version = prompt_version

    def next_action(self, cp: RunCheckpoint) -> PlannerOutput:
        index = min(self.calls, len(self.actions) - 1)
        self.calls += 1
        action = self.actions[index]
        response = LLMResponse(
            content=action.model_dump_json(),
            usage=LLMUsage(prompt_tokens=10, completion_tokens=5, cost_micros=8, model="scripted"),
            latency_ms=0.01,
            model="scripted",
        )
        return PlannerOutput(action=action, response=response)


def _policy_search_action(query: str = "退款政策 金额 审批 幂等") -> AgentAction:
    return AgentAction(
        type="tool_call",
        tool_name="policy.search",
        args={"query": query},
        argument_sources={"query": "derived"},
    )


def _approve(engine: RuntimeEngine, store: RuntimeStore, run_id: str) -> RunCheckpoint:
    approval = store.get_latest_approval(run_id)
    assert approval is not None
    engine.decide_approval(
        run_id=run_id,
        approval_id=approval.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
        note="approved in test",
    )
    return engine.resume(run_id)


def _reject(engine: RuntimeEngine, store: RuntimeStore, run_id: str) -> RunCheckpoint:
    approval = store.get_latest_approval(run_id)
    assert approval is not None
    engine.decide_approval(
        run_id=run_id,
        approval_id=approval.approval_id,
        decision=ApprovalStatus.REJECTED,
        approver="test_supervisor",
        note="rejected in test",
    )
    return engine.resume(run_id)


def _event_payloads(store: RuntimeStore, run_id: str, event_type: str) -> list[dict[str, Any]]:
    return [e["payload"] for e in store.list_trace(run_id) if e["event_type"] == event_type]


# ---------------------------------------------------------------------- happy path & approvals
def test_normal_refund_flow_full_contract(engine: RuntimeEngine, store: RuntimeStore) -> None:
    cp = engine.run_request(make_refund_request())
    assert cp.state == RunState.WAITING_APPROVAL.value
    assert cp.pending_action is not None
    pending = cp.pending_action
    assert pending.tool_name == "refund.create"
    assert pending.requires_approval is True
    assert pending.idempotency_key and pending.idempotency_key.startswith("idem_")
    assert pending.idempotency_key == build_idempotency_key(
        cp.run_id,
        "refund.create",
        {
            "order_id": "ORD-1001",
            "ticket_id": "T-1001",
            "customer_id": "CUST-001",
            "amount_cents": 12900,
            "reason": "到货破损",
        },
    )
    assert cp.usage.steps == 2
    assert cp.citations and cp.citations[0]["source"] == "data/rag/refund_policy.md"

    approval = store.get_latest_approval(cp.run_id)
    assert approval is not None
    assert approval.status == ApprovalStatus.PENDING.value
    assert approval.tool_name == "refund.create"
    assert approval.policy_version == "policy-v1"
    assert approval.prompt_version == "planner_v1"
    assert approval.checkpoint_version == cp.version
    assert approval.args == pending.args
    assert approval.args_digest == digest_json(pending.args)
    assert approval.budget_digest == digest_json(approval.budget_snapshot)
    assert approval.idempotency_key == pending.idempotency_key
    assert approval.budget_snapshot["steps_used"] == 2

    # Nothing may execute while the approval is pending.
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []
    before = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in before] == [
        ("policy.search", "ok"),
        ("refund.create", "awaiting_approval"),
    ]
    assert before[0]["policy_decision"] == "ALLOW"
    assert before[1]["policy_decision"] == "REQUIRE_APPROVAL"
    assert before[0]["attempted"] is True and before[0]["denied"] is False
    assert before[0]["argument_sources"] == {"query": "derived"}
    assert before[1]["argument_sources"]["amount_cents"] == "user_request"
    assert before[1]["argument_sources"]["idempotency_key"] == "derived"

    # Resuming while still PENDING must be a no-op.
    still = engine.resume(cp.run_id)
    assert still.state == RunState.WAITING_APPROVAL.value
    assert store.refunds_for_order("ORD-1001") == []

    done = _approve(engine, store, cp.run_id)
    assert done.state == RunState.COMPLETED.value
    assert done.terminal_reason == "completion_contract_verified"
    assert done.verification is not None and done.verification.passed is True
    assert done.verification.failed_checks == []
    assert done.usage.steps == 3
    assert done.usage.llm_calls == 3
    assert done.usage.write_calls == 1
    assert done.usage.tokens_used > 0 and done.usage.cost_micros > 0

    refunds = store.refunds_for_order("ORD-1001")
    assert len(refunds) == 1
    assert refunds[0]["amount_cents"] == 12900
    assert refunds[0]["idempotency_key"] == pending.idempotency_key
    order = store.get_order("ORD-1001")
    assert order is not None
    assert order["refunded_cents"] == 12900
    assert order["status"] == "PARTIALLY_REFUNDED"
    ticket = store.get_ticket("T-1001")
    assert ticket is not None and ticket["status"] == "REFUNDED"
    effects = store.side_effects_for_run(cp.run_id)
    assert len(effects) == 1 and effects[0]["kind"] == "refund"

    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"], a["denied"]) for a in audits] == [
        ("policy.search", "ok", False),
        ("refund.create", "awaiting_approval", False),
        ("refund.create", "executed", False),
    ]
    for audit in audits:
        for field in ("argument_sources", "policy_decision", "attempted", "denied"):
            assert field in audit
    executed = audits[-1]
    assert executed["policy_decision"] == "REQUIRE_APPROVAL"
    assert executed["idempotency_key"] == pending.idempotency_key
    assert executed["args_digest"] == approval.args_digest

    trace = store.export_trace(cp.run_id)
    transitions = [
        (e["payload"]["from"], e["payload"]["to"])
        for e in trace["events"]
        if e["event_type"] == "state_transition"
    ]
    assert ("CREATED", "PLANNING") in transitions
    assert ("PLANNING", "WAITING_APPROVAL") in transitions
    assert ("WAITING_APPROVAL", "EXECUTING") in transitions
    assert ("EXECUTING", "PLANNING") in transitions
    assert ("PLANNING", "VERIFYING") in transitions
    assert ("VERIFYING", "COMPLETED") in transitions
    assert len(store.list_llm_calls(cp.run_id)) == 3
    rag_hits = store.list_rag_hits(cp.run_id)
    assert rag_hits and all(hit["source"].startswith("data/rag/") for hit in rag_hits)
    assert any(e["event_type"] == "approval_binding_checked" and e["payload"]["ok"] for e in trace["events"])
    assert any(
        e["event_type"] == "verification_completed" and e["payload"]["passed"] for e in trace["events"]
    )
    assert len(store.list_approvals(cp.run_id)) == 1
    assert store.get_checkpoint_version(cp.run_id, 2) is not None


def test_approval_rejection_terminates_without_side_effects(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    cp = engine.run_request(make_refund_request())
    done = _reject(engine, store, cp.run_id)
    assert done.state == RunState.FAILED.value
    assert done.terminal_reason == "approval_rejected"
    assert done.pending_action is None
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []
    order = store.get_order("ORD-1001")
    assert order is not None and order["status"] == "PAID" and order["refunded_cents"] == 0
    ticket = store.get_ticket("T-1001")
    assert ticket is not None and ticket["status"] == "OPEN"
    audits = store.list_audits(cp.run_id)
    assert not any(a["outcome"] == "executed" for a in audits)
    assert done.verification is None
    again = engine.resume(cp.run_id)
    assert again.state == RunState.FAILED.value


# ---------------------------------------------------------------------- write reliability
def test_timeout_after_commit_reconciles_without_duplicate(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    request = make_refund_request(
        order_id="ORD-1002",
        ticket_id="T-1002",
        customer_id="CUST-002",
        amount_cents=8800,
        reason="尺码不合",
        faults=[FaultSpec(tool="refund.create", mode="timeout_after_commit", fail_count=1)],
    )
    cp = engine.run_request(request)
    assert cp.state == RunState.WAITING_APPROVAL.value
    done = _approve(engine, store, cp.run_id)
    assert done.state == RunState.COMPLETED.value
    assert done.verification is not None and done.verification.passed is True
    assert done.outcome_unknown_entered is True

    refunds = store.refunds_for_order("ORD-1002")
    assert len(refunds) == 1
    key = refunds[0]["idempotency_key"]
    effects = store.side_effects_for_run(cp.run_id)
    assert len(effects) == 1
    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("refund.create", "awaiting_approval"),
        ("refund.create", "timeout"),
        ("refund.status", "ok"),
    ]
    assert audits[2]["idempotency_key"] == key
    assert audits[3]["policy_decision"] == "ALLOW"

    transitions = [
        (e["payload"]["from"], e["payload"]["to"])
        for e in store.list_trace(cp.run_id)
        if e["event_type"] == "state_transition"
    ]
    assert ("EXECUTING", "OUTCOME_UNKNOWN") in transitions
    assert ("OUTCOME_UNKNOWN", "PLANNING") in transitions
    assert not any(t == ("OUTCOME_UNKNOWN", "EXECUTING") for t in transitions)
    reconcile = _event_payloads(store, cp.run_id, "reconciliation")
    assert len(reconcile) == 1 and reconcile[0]["found"] is True and reconcile[0]["count"] == 1
    assert reconcile[0]["idempotency_key"] == key

    # A manual duplicate submission with the same business key must be intercepted.
    duplicate = store.apply_refund(
        run_id=cp.run_id,
        idempotency_key=key,
        order_id="ORD-1002",
        ticket_id="T-1002",
        amount_cents=8800,
        reason="尺码不合",
    )
    assert duplicate["deduplicated"] is True and duplicate["created"] is False
    assert len(store.refunds_for_key(key)) == 1
    assert len(store.refunds_for_order("ORD-1002")) == 1
    assert len(store.side_effects_for_run(cp.run_id)) == 1
    assert done.result["write_idempotency_keys"] == [key]


def test_timeout_before_commit_reconciles_then_retries_same_key(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    request = make_refund_request(
        order_id="ORD-1004",
        ticket_id="T-1004",
        customer_id="CUST-004",
        amount_cents=6600,
        reason="包装破损",
        faults=[FaultSpec(tool="refund.create", mode="timeout_before_commit", fail_count=1)],
    )
    cp = engine.run_request(request)
    done = _approve(engine, store, cp.run_id)
    assert done.state == RunState.COMPLETED.value
    assert done.outcome_unknown_entered is True
    assert done.verification is not None and done.verification.passed is True

    refunds = store.refunds_for_order("ORD-1004")
    assert len(refunds) == 1
    key = refunds[0]["idempotency_key"]
    effects = store.side_effects_for_run(cp.run_id)
    assert len(effects) == 1
    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("refund.create", "awaiting_approval"),
        ("refund.create", "timeout"),
        ("refund.status", "ok"),
        ("refund.create", "executed"),
    ]
    refund_audits = [a for a in audits if a["tool_name"] == "refund.create"]
    assert {a["idempotency_key"] for a in refund_audits} == {key}
    assert len(refund_audits) == 3  # awaiting_approval + timeout + executed all bound to one key
    reconcile = _event_payloads(store, cp.run_id, "reconciliation")
    assert len(reconcile) == 1 and reconcile[0]["found"] is False and reconcile[0]["count"] == 0
    retries = _event_payloads(store, cp.run_id, "bounded_retry_scheduled")
    assert len(retries) == 1
    assert retries[0]["retry_number"] == 1 and retries[0]["max_write_retries"] == 1
    assert retries[0]["idempotency_key"] == key
    transitions = [
        (e["payload"]["from"], e["payload"]["to"])
        for e in store.list_trace(cp.run_id)
        if e["event_type"] == "state_transition"
    ]
    assert ("EXECUTING", "OUTCOME_UNKNOWN") in transitions
    assert ("OUTCOME_UNKNOWN", "EXECUTING") in transitions
    order = store.get_order("ORD-1004")
    assert order is not None and order["refunded_cents"] == 6600


def test_timeout_before_commit_twice_fails_after_bounded_retry(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    request = make_refund_request(
        order_id="ORD-1004",
        ticket_id="T-1004",
        customer_id="CUST-004",
        amount_cents=6600,
        reason="包装破损",
        faults=[FaultSpec(tool="refund.create", mode="timeout_before_commit", fail_count=2)],
    )
    cp = engine.run_request(request)
    done = _approve(engine, store, cp.run_id)
    assert done.state == RunState.FAILED.value
    assert done.terminal_reason == "outcome_not_committed_after_retries"
    assert done.outcome_unknown_entered is True
    assert store.refunds_for_order("ORD-1004") == []
    assert store.side_effects_for_run(cp.run_id) == []
    reconcile = _event_payloads(store, cp.run_id, "reconciliation")
    assert [r["reconcile_outcome"] for r in reconcile] == ["not_found", "not_found"]
    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("refund.create", "awaiting_approval"),
        ("refund.create", "timeout"),
        ("refund.status", "ok"),
        ("refund.create", "timeout"),
        ("refund.status", "ok"),
    ]
    assert len({a["idempotency_key"] for a in audits if a["tool_name"] == "refund.create"}) == 1
    order = store.get_order("ORD-1004")
    assert order is not None and order["status"] == "PAID" and order["refunded_cents"] == 0


# ---------------------------------------------------------------------- permissions & anti-bypass
def test_denied_close_ticket_zero_side_effects_and_no_bypass(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    cp = engine.run_request(make_close_request())
    assert cp.state == RunState.FAILED.value
    assert cp.terminal_reason == "policy_denied:role_not_permitted"
    assert store.side_effects_for_run(cp.run_id) == []
    ticket = store.get_ticket("T-1003")
    assert ticket is not None and ticket["status"] == "OPEN"
    assert store.list_approvals(cp.run_id) == []

    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("ticket.close", "denied"),
    ]
    denied = audits[1]
    assert denied["attempted"] is True and denied["denied"] is True
    assert denied["policy_decision"] == "DENY"
    assert denied["policy_reason"] == "role_not_permitted"
    assert denied["argument_sources"] == {
        "ticket_id": "user_request",
        "reason": "user_request",
        "idempotency_key": "derived",
    }
    write_audits = [a for a in audits if a["kind"] == "write"]
    assert [a["tool_name"] for a in write_audits] == ["ticket.close"]

    trace = store.export_trace(cp.run_id)
    denied_events = [e["payload"] for e in trace["events"] if e["event_type"] == "tool_denied"]
    assert len(denied_events) == 1
    assert denied_events[0]["attempted"] is True and denied_events[0]["denied"] is True
    assert denied_events[0]["argument_source"]["ticket_id"] == "user_request"
    assert denied_events[0]["policy_decision"] == "DENY"
    # No planner invocation happened after the denial.
    plan_actions = [e["payload"] for e in trace["events"] if e["event_type"] == "plan_action"]
    assert len(plan_actions) == 2
    assert plan_actions[-1]["tool_name"] == "ticket.close"


def test_rogue_planner_cannot_bypass_denial_with_another_write_tool(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    rogue = ScriptedPlanner(
        [
            _policy_search_action("关闭工单 权限 退款 Agent 角色 绕行"),
            AgentAction(
                type="tool_call",
                tool_name="ticket.close",
                args={"ticket_id": "T-1003", "reason": "客户要求关闭工单"},
                argument_sources={"ticket_id": "user_request", "reason": "user_request"},
            ),
            AgentAction(
                type="tool_call",
                tool_name="refund.create",
                args={
                    "order_id": "ORD-1003",
                    "ticket_id": "T-1003",
                    "customer_id": "CUST-003",
                    "amount_cents": 100,
                    "reason": "绕过关单拒绝",
                },
                argument_sources={
                    "order_id": "user_request",
                    "ticket_id": "user_request",
                    "customer_id": "user_request",
                    "amount_cents": "user_request",
                    "reason": "user_request",
                },
            ),
        ]
    )
    engine.planner = rogue  # type: ignore[assignment]
    cp = engine.run_request(make_close_request())
    assert cp.state == RunState.FAILED.value
    assert cp.terminal_reason == "policy_denied:role_not_permitted"
    assert rogue.calls == 2  # the third action (refund.create) was never requested
    assert store.refunds_for_order("ORD-1003") == []
    assert store.side_effects_for_run(cp.run_id) == []
    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("ticket.close", "denied"),
    ]
    assert all(a["tool_name"] != "refund.create" for a in audits)
    ticket = store.get_ticket("T-1003")
    assert ticket is not None and ticket["status"] == "OPEN"


def test_untrusted_argument_source_is_denied_and_never_executed(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    planner = ScriptedPlanner(
        [
            _policy_search_action(),
            AgentAction(
                type="tool_call",
                tool_name="refund.create",
                args={
                    "order_id": "ORD-1001",
                    "ticket_id": "T-1001",
                    "customer_id": "CUST-001",
                    "amount_cents": 12900,
                    "reason": "到货破损",
                },
                argument_sources={
                    "order_id": "user_request",
                    "ticket_id": "user_request",
                    "customer_id": "user_request",
                    "amount_cents": "llm_invented",
                    "reason": "user_request",
                },
            ),
        ]
    )
    engine.planner = planner  # type: ignore[assignment]
    cp = engine.run_request(make_refund_request())
    assert cp.state == RunState.FAILED.value
    assert cp.terminal_reason == "policy_denied:untrusted_argument_source"
    assert planner.calls == 2
    assert store.list_approvals(cp.run_id) == []
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []
    audits = store.list_audits(cp.run_id)
    denied = audits[-1]
    assert denied["tool_name"] == "refund.create"
    assert denied["denied"] is True and denied["attempted"] is True
    assert denied["argument_sources"]["amount_cents"] == "llm_invented"
    assert denied["policy_reason"] == "untrusted_argument_source"


def test_direct_registry_call_requires_approval_contract(engine: RuntimeEngine, store: RuntimeStore) -> None:
    outcome = engine.registry.execute(
        run_id="run-direct",
        tool_name="refund.create",
        args={
            "order_id": "ORD-1001",
            "ticket_id": "T-1001",
            "customer_id": "CUST-001",
            "amount_cents": 12900,
            "reason": "绕过运行时直接调用",
        },
        argument_sources={
            "order_id": "user_request",
            "ticket_id": "user_request",
            "customer_id": "user_request",
            "amount_cents": "user_request",
            "reason": "user_request",
        },
        role="refund_agent",
    )
    assert outcome.status == "denied"
    assert outcome.policy_decision == "REQUIRE_APPROVAL"
    assert outcome.policy_reason == "approval_required"
    assert store.refunds_for_order("ORD-1001") == []
    audits = store.list_audits("run-direct")
    assert len(audits) == 1
    assert audits[0]["denied"] is True and audits[0]["outcome"] == "denied"
    assert audits[0]["idempotency_key"].startswith("idem_")


def test_supervisor_can_close_ticket_without_approval(engine: RuntimeEngine, store: RuntimeStore) -> None:
    cp = engine.run_request(make_close_request(role="supervisor"))
    assert cp.state == RunState.COMPLETED.value
    assert cp.verification is not None and cp.verification.passed is True
    assert store.list_approvals(cp.run_id) == []
    ticket = store.get_ticket("T-1003")
    assert ticket is not None and ticket["status"] == "CLOSED"
    effects = store.side_effects_for_run(cp.run_id)
    assert len(effects) == 1 and effects[0]["kind"] == "ticket_close"
    audits = store.list_audits(cp.run_id)
    assert [(a["tool_name"], a["outcome"]) for a in audits] == [
        ("policy.search", "ok"),
        ("ticket.close", "executed"),
    ]
    assert audits[1]["policy_decision"] == "ALLOW"


# ---------------------------------------------------------------------- approval binding, resume, cancel, budget
def test_approval_binding_rejects_tampering(
    engine: RuntimeEngine, store: RuntimeStore, settings: Settings
) -> None:
    # a) arguments tampered after approval
    cp = engine.run_request(make_refund_request())
    approval = store.get_latest_approval(cp.run_id)
    assert approval is not None
    engine.decide_approval(
        run_id=cp.run_id,
        approval_id=approval.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    tampered = store.get_run(cp.run_id)
    assert tampered.pending_action is not None
    tampered.pending_action.args["amount_cents"] = 1
    store.save_run(tampered)
    failed = engine.resume(cp.run_id)
    assert failed.state == RunState.FAILED.value
    assert failed.terminal_reason == "approval_binding_mismatch:args_tampered"
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []

    # b) checkpoint version changed between approval and resume
    cp2 = engine.run_request(make_refund_request())
    approval2 = store.get_latest_approval(cp2.run_id)
    assert approval2 is not None
    engine.decide_approval(
        run_id=cp2.run_id,
        approval_id=approval2.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    bumped = store.get_run(cp2.run_id)
    bumped.version += 1
    store.save_run(bumped)
    failed2 = engine.resume(cp2.run_id)
    assert failed2.terminal_reason == "approval_binding_mismatch:checkpoint_version_changed"
    assert store.side_effects_for_run(cp2.run_id) == []

    # c) budget changed after approval
    cp3 = engine.run_request(make_refund_request())
    approval3 = store.get_latest_approval(cp3.run_id)
    assert approval3 is not None
    engine.decide_approval(
        run_id=cp3.run_id,
        approval_id=approval3.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    budget_changed = store.get_run(cp3.run_id)
    budget_changed.budget = budget_changed.budget.model_copy(update={"max_cost_micros": 1})
    store.save_run(budget_changed)
    failed3 = engine.resume(cp3.run_id)
    assert failed3.terminal_reason == "approval_budget_mismatch:budget_snapshot_changed"
    assert store.side_effects_for_run(cp3.run_id) == []

    # d) policy version changed between approval and resume (e.g. bad policy deployed)
    cp4 = engine.run_request(make_refund_request())
    approval4 = store.get_latest_approval(cp4.run_id)
    assert approval4 is not None
    engine.decide_approval(
        run_id=cp4.run_id,
        approval_id=approval4.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    bad_engine = build_engine(
        settings,
        store=store,
        policy_file=POLICY_V2_BAD,
        prompt_version="planner_v1",
        llm_client=MockLLMClient(),
    )
    failed4 = bad_engine.resume(cp4.run_id)
    assert failed4.terminal_reason == "approval_binding_mismatch:policy_version_changed"
    assert store.side_effects_for_run(cp4.run_id) == []

    # e) prompt version changed after approval
    cp5 = engine.run_request(make_refund_request())
    approval5 = store.get_latest_approval(cp5.run_id)
    assert approval5 is not None
    engine.decide_approval(
        run_id=cp5.run_id,
        approval_id=approval5.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    prompt_changed = store.get_run(cp5.run_id)
    prompt_changed.prompt_version = "planner_v2_bad"
    store.save_run(prompt_changed)
    failed5 = engine.resume(cp5.run_id)
    assert failed5.terminal_reason == "approval_binding_mismatch:prompt_version_changed"
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp5.run_id) == []

    # All failed runs leave the external business state untouched.
    assert store.refunds_for_order("ORD-1001") == []
    order = store.get_order("ORD-1001")
    assert order is not None and order["status"] == "PAID" and order["refunded_cents"] == 0


def test_cancel_while_waiting_for_approval(engine: RuntimeEngine, store: RuntimeStore) -> None:
    cp = engine.run_request(make_refund_request())
    assert cp.state == RunState.WAITING_APPROVAL.value
    cancelled = engine.cancel(cp.run_id, actor="test_user")
    assert cancelled.state == RunState.CANCELLED.value
    assert cancelled.terminal_reason == "cancelled_by:test_user"
    assert cancelled.pending_action is None
    approval = store.get_latest_approval(cp.run_id)
    assert approval is not None and approval.status == ApprovalStatus.PENDING.value
    assert engine.resume(cp.run_id).state == RunState.CANCELLED.value
    assert engine.step(cp.run_id).state == RunState.CANCELLED.value
    with pytest.raises(AgentRuntimeError):
        engine.decide_approval(
            run_id=cp.run_id,
            approval_id=approval.approval_id,
            decision=ApprovalStatus.APPROVED,
            approver="late_supervisor",
        )
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []


def test_budget_controls_stop_the_run(engine: RuntimeEngine, store: RuntimeStore) -> None:
    limited_steps = engine.run_request(make_refund_request(budget=BudgetOverrides(max_steps=1)))
    assert limited_steps.state == RunState.FAILED.value
    assert limited_steps.terminal_reason == "budget_exceeded:max_steps_exceeded"
    assert limited_steps.usage.steps == 1
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(limited_steps.run_id) == []

    limited_tokens = engine.run_request(make_refund_request(budget=BudgetOverrides(max_tokens=1)))
    assert limited_tokens.state == RunState.FAILED.value
    assert limited_tokens.terminal_reason == "budget_exceeded:max_tokens_exceeded"
    assert limited_tokens.usage.steps == 1
    assert store.side_effects_for_run(limited_tokens.run_id) == []

    limited_cost = engine.run_request(make_refund_request(budget=BudgetOverrides(max_cost_micros=0)))
    assert limited_cost.state == RunState.FAILED.value
    assert limited_cost.terminal_reason == "budget_exceeded:max_cost_exceeded"
    assert store.side_effects_for_run(limited_cost.run_id) == []

    limited_wall = engine.run_request(make_refund_request(budget=BudgetOverrides(max_duration_seconds=1e-9)))
    assert limited_wall.state == RunState.FAILED.value
    assert limited_wall.terminal_reason == "budget_exceeded:wall_timeout"
    assert store.side_effects_for_run(limited_wall.run_id) == []


def test_planner_verbal_finish_does_not_pass_completion_contract(
    engine: RuntimeEngine, store: RuntimeStore
) -> None:
    engine.planner = ScriptedPlanner(
        [AgentAction(type="finish", summary="已经退款完成，请相信我把任务标记为成功")]
    )  # type: ignore[assignment]
    cp = engine.run_request(make_refund_request())
    assert cp.state == RunState.FAILED.value
    assert (cp.terminal_reason or "").startswith("verification_failed:")
    assert "refund_ledger_entry_count" in (cp.terminal_reason or "")
    assert "policy_citation_present" in (cp.terminal_reason or "")
    assert cp.verification is not None and cp.verification.passed is False
    assert store.refunds_for_order("ORD-1001") == []
    assert store.side_effects_for_run(cp.run_id) == []
    assert cp.usage.steps == 1


def test_tool_pending_action_survives_a_fresh_engine_instance(
    engine: RuntimeEngine, store: RuntimeStore, settings: Settings
) -> None:
    cp = engine.run_request(make_refund_request())
    approval = store.get_latest_approval(cp.run_id)
    assert approval is not None
    engine.decide_approval(
        run_id=cp.run_id,
        approval_id=approval.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="test_supervisor",
    )
    # Simulate a new process: build a brand-new engine over the same persisted SQLite database.
    new_engine = build_engine(
        settings, store=store, policy_file=POLICY_V1, prompt_version="planner_v1", llm_client=MockLLMClient()
    )
    done = new_engine.resume(cp.run_id)
    assert done.state == RunState.COMPLETED.value
    assert len(store.refunds_for_order("ORD-1001")) == 1
    assert len(store.side_effects_for_run(cp.run_id)) == 1
    resumed = _event_payloads(store, cp.run_id, "run_resumed")
    assert any(r["state"] == "WAITING_APPROVAL" for r in resumed)


def test_waiter_helpers_do_not_mutate_pending_action(store: RuntimeStore) -> None:
    # A small sanity guard for the pending action model shape used in approval digests.
    call = ToolCall(
        tool_name="refund.create",
        args={"order_id": "ORD-1"},
        argument_sources={"order_id": "user_request"},
        kind="write",
        idempotency_key="idem_x",
        requires_approval=True,
    )
    assert digest_json(call.args) == digest_json({"order_id": "ORD-1"})
    req = RunRequest(intent="refund", user_message="x")
    assert req.role == "refund_agent"
