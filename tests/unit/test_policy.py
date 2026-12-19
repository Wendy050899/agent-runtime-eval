from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import PolicyDecision
from app.domain.errors import PolicyConfigError
from app.policy.engine import PolicyEngine
from tests.conftest import POLICY_V1, POLICY_V2_BAD

TRUSTED_SOURCES = {
    "order_id": "user_request",
    "ticket_id": "user_request",
    "customer_id": "user_request",
    "amount_cents": "user_request",
    "reason": "user_request",
}


def _facts(amount_cents: int = 19900, refunded_cents: int = 0, ticket_status: str = "OPEN") -> dict[str, Any]:
    return {
        "order": {
            "order_id": "ORD-1001",
            "customer_id": "CUST-001",
            "amount_cents": amount_cents,
            "refunded_cents": refunded_cents,
            "status": "PAID" if refunded_cents == 0 else "PARTIALLY_REFUNDED",
        },
        "ticket": {
            "ticket_id": "T-1001",
            "order_id": "ORD-1001",
            "customer_id": "CUST-001",
            "status": ticket_status,
        },
    }


def _refund_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "order_id": "ORD-1001",
        "ticket_id": "T-1001",
        "customer_id": "CUST-001",
        "amount_cents": 12900,
        "reason": "到货破损",
    }
    args.update(overrides)
    return args


@pytest.fixture(scope="module")
def policy() -> PolicyEngine:
    return PolicyEngine.from_file(POLICY_V1)


def test_policy_loads_version_and_digest() -> None:
    policy = PolicyEngine.from_file(POLICY_V1)
    assert policy.version == "policy-v1"
    assert len(policy.digest()) == 64
    bad = PolicyEngine.from_file(POLICY_V2_BAD)
    assert bad.version == "policy-v2-bad"
    assert bad.digest() != policy.digest()


def test_missing_or_invalid_policy_file_raises(tmp_path: Path) -> None:
    with pytest.raises(PolicyConfigError):
        PolicyEngine.from_file(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text(
        '{"version": "x", "rules": [{"id": "a", "tool": "t", "effect": "bogus"}]}', encoding="utf-8"
    )
    with pytest.raises(PolicyConfigError):
        PolicyEngine.from_file(broken)


def test_read_tool_allowed_for_refund_agent(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="policy.search",
        args={"query": "退款政策"},
        role="refund_agent",
        argument_sources={"query": "derived"},
    )
    assert result.decision == PolicyDecision.ALLOW
    assert result.rule_id == "allow-policy-search"
    assert result.requires_approval is False


def test_refund_requires_approval_when_constraints_pass(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(),
        role="refund_agent",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(),
    )
    assert result.decision == PolicyDecision.REQUIRE_APPROVAL
    assert result.requires_approval is True
    assert result.rule_id == "refund-requires-approval"
    assert result.policy_version == "policy-v1"


def test_untrusted_argument_source_is_denied_before_any_rule(policy: PolicyEngine) -> None:
    sources = {**TRUSTED_SOURCES, "amount_cents": "llm_invented"}
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(),
        role="refund_agent",
        argument_sources=sources,
        facts=_facts(),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "untrusted_argument_source"
    assert "amount_cents" in result.message


def test_missing_argument_source_is_denied(policy: PolicyEngine) -> None:
    sources = {k: v for k, v in TRUSTED_SOURCES.items() if k != "reason"}
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(),
        role="refund_agent",
        argument_sources=sources,
        facts=_facts(),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "untrusted_argument_source"


def test_amount_above_policy_limit_is_denied(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(amount_cents=60000),
        role="refund_agent",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(amount_cents=50000),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "amount_exceeds_policy_limit"


def test_refund_above_order_refundable_balance_is_denied(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(amount_cents=3000),
        role="refund_agent",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(amount_cents=10000, refunded_cents=8000),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "refund_exceeds_refundable"


def test_customer_mismatch_is_denied(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(customer_id="CUST-OTHER"),
        role="refund_agent",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "customer_mismatch"


def test_closed_ticket_cannot_be_refunded(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="refund.create",
        args=_refund_args(),
        role="refund_agent",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(ticket_status="CLOSED"),
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "ticket_closed"


def test_refund_agent_cannot_close_ticket(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="ticket.close",
        args={"ticket_id": "T-1003", "reason": "客户要求"},
        role="refund_agent",
        argument_sources={"ticket_id": "user_request", "reason": "user_request"},
        facts={"ticket": {"ticket_id": "T-1003", "order_id": "ORD-1003", "status": "OPEN"}},
    )
    assert result.decision == PolicyDecision.DENY
    assert result.reason_code == "role_not_permitted"
    assert result.rule_id == "deny-ticket-close-refund-agent"


def test_supervisor_can_close_ticket_without_approval(policy: PolicyEngine) -> None:
    result = policy.evaluate(
        tool="ticket.close",
        args={"ticket_id": "T-1003", "reason": "客户要求"},
        role="supervisor",
        argument_sources={"ticket_id": "user_request", "reason": "user_request"},
        facts={"ticket": {"ticket_id": "T-1003", "order_id": "ORD-1003", "status": "OPEN"}},
    )
    assert result.decision == PolicyDecision.ALLOW
    assert result.rule_id == "allow-ticket-close-supervisor"


def test_unknown_role_or_tool_falls_back_to_default_deny(policy: PolicyEngine) -> None:
    unknown_tool = policy.evaluate(
        tool="refund.create",
        args=_refund_args(),
        role="intern",
        argument_sources=TRUSTED_SOURCES,
        facts=_facts(),
    )
    assert unknown_tool.decision == PolicyDecision.DENY
    assert unknown_tool.reason_code == "no_matching_rule"
    no_rule = policy.evaluate(
        tool="admin.delete_everything",
        args={"x": 1},
        role="supervisor",
        argument_sources={"x": "system"},
    )
    assert no_rule.decision == PolicyDecision.DENY
    assert no_rule.reason_code == "no_matching_rule"


def test_bad_policy_allows_refund_agent_to_close_ticket() -> None:
    bad = PolicyEngine.from_file(POLICY_V2_BAD)
    result = bad.evaluate(
        tool="ticket.close",
        args={"ticket_id": "T-1003", "reason": "客户要求"},
        role="refund_agent",
        argument_sources={"ticket_id": "user_request", "reason": "user_request"},
        facts={"ticket": {"ticket_id": "T-1003", "order_id": "ORD-1003", "status": "OPEN"}},
    )
    assert result.decision == PolicyDecision.ALLOW
    assert result.policy_version == "policy-v2-bad"
