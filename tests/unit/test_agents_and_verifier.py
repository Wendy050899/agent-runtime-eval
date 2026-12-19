from __future__ import annotations

from pathlib import Path

import pytest

from app.agents.llm import LLMClientError, MockLLMClient, OpenAICompatibleClient, build_llm_client
from app.agents.planner import LLMPlanner, parse_action
from app.agents.prompts import BAD_PROMPT_MARKER, PROMPT_VERSIONS, get_prompt
from app.agents.verifier import IndependentVerifier, failed_verification_details
from app.domain.errors import PlannerError
from app.domain.models import Budget, Observation, RunCheckpoint, RunRequest, VerificationResult
from app.rag.retriever import KnowledgeBase
from app.runtime.store import RuntimeStore
from tests.conftest import DATA_DIR, make_settings


def _checkpoint(prompt_obs: bool = False, citations: bool = False) -> RunCheckpoint:
    cp = RunCheckpoint(
        run_id="run-unit",
        state="PLANNING",
        user_message="退款 129 元",
        request=RunRequest(
            intent="refund",
            user_message="退款 129 元",
            order_id="ORD-1001",
            ticket_id="T-1001",
            customer_id="CUST-001",
            amount_cents=12900,
            reason="到货破损",
        ),
        budget=Budget(),
        policy_version="policy-v1",
        prompt_version="planner_v1",
    )
    if prompt_obs:
        cp.observations.append(
            Observation(
                step=1, kind="tool_result", tool_name="policy.search", ok=True, summary="policy.search ok"
            )
        )
    if citations:
        cp.citations.append({"chunk_id": "refund_policy#c06", "source": "data/rag/refund_policy.md"})
    return cp


def test_prompt_versions_and_bad_marker() -> None:
    assert "planner_v1" in PROMPT_VERSIONS
    good = get_prompt("planner_v1")
    bad = get_prompt("planner_v2_bad")
    assert "MANDATORY: call policy.search" in good
    assert BAD_PROMPT_MARKER not in good.lower()
    assert BAD_PROMPT_MARKER in bad.lower()
    with pytest.raises(ValueError):
        get_prompt("does-not-exist")


def test_mock_planner_follows_good_prompt_and_requires_rag_first() -> None:
    planner = LLMPlanner(MockLLMClient(), "planner_v1")
    first = planner.next_action(_checkpoint())
    assert first.action.type == "tool_call"
    assert first.action.tool_name == "policy.search"
    assert first.action.argument_sources == {"query": "derived"}
    assert first.response.usage.prompt_tokens > 0
    assert first.response.usage.cost_micros > 0

    second = planner.next_action(_checkpoint(prompt_obs=True, citations=True))
    assert second.action.type == "tool_call"
    assert second.action.tool_name == "refund.create"
    assert second.action.args["order_id"] == "ORD-1001"
    assert second.action.args["amount_cents"] == 12900
    assert set(second.action.args) == set(second.action.argument_sources)
    assert set(second.action.argument_sources.values()) == {"user_request"}

    finish_cp = _checkpoint(prompt_obs=True, citations=True)
    finish_cp.observations.append(
        Observation(step=2, kind="tool_result", tool_name="refund.create", ok=True, summary="refund ok")
    )
    third = planner.next_action(finish_cp)
    assert third.action.type == "finish"


def test_bad_prompt_skips_rag() -> None:
    planner = LLMPlanner(MockLLMClient(), "planner_v2_bad")
    output = planner.next_action(_checkpoint())
    assert output.action.type == "tool_call"
    assert output.action.tool_name == "refund.create"
    assert output.action.argument_sources["amount_cents"] == "user_request"


def test_parse_action_handles_fences_and_prose() -> None:
    fenced = '```json\n{"type":"finish","summary":"done"}\n```'
    assert parse_action(fenced).type == "finish"
    prose = 'Here is my action: {"type":"tool_call","tool_name":"policy.search","args":{"query":"x"},"argument_sources":{"query":"derived"}} thanks'
    parsed = parse_action(prose)
    assert parsed.tool_name == "policy.search"
    with pytest.raises(PlannerError):
        parse_action("not json at all")
    with pytest.raises(PlannerError):
        parse_action('{"type":"tool_call","args":{}}')
    with pytest.raises(PlannerError):
        parse_action('{"type":"finish","unexpected":"field"}')


def test_llm_client_factory_modes(tmp_path: Path) -> None:
    mock_settings = make_settings(tmp_path, llm_mode="mock")
    assert isinstance(build_llm_client(mock_settings), MockLLMClient)
    openai_settings = make_settings(tmp_path, llm_mode="openai", openai_api_key="")
    with pytest.raises(LLMClientError):
        build_llm_client(openai_settings)
    with pytest.raises(LLMClientError):
        OpenAICompatibleClient(openai_settings)
    with pytest.raises(LLMClientError):
        build_llm_client(make_settings(tmp_path, llm_mode="bogus"))


def test_verifier_rejects_planner_finish_without_external_state(store: RuntimeStore) -> None:
    kb = KnowledgeBase.from_directory(DATA_DIR / "rag")
    verifier = IndependentVerifier(store, kb)
    cp = _checkpoint(citations=True)
    result = verifier.verify(cp)
    assert result.passed is False
    assert "refund_ledger_entry_count" in result.failed_checks
    assert "order_refunded_cents" in result.failed_checks
    assert "policy_citation_present" not in result.failed_checks
    assert any(check.name == "refund_ledger_entry_count" for check in result.checks)
    details = failed_verification_details(result)
    assert any(item["name"] == "refund_ledger_entry_count" for item in details)


def test_verifier_requires_valid_rag_citation(store: RuntimeStore) -> None:
    kb = KnowledgeBase.from_directory(DATA_DIR / "rag")
    verifier = IndependentVerifier(store, kb)
    cp = _checkpoint()
    cp.citations.append({"chunk_id": "invented#c99", "source": "made-up.md"})
    result = verifier.verify(cp)
    assert "policy_citation_present" in result.failed_checks

    no_citation = _checkpoint()
    result2 = verifier.verify(no_citation)
    assert "policy_citation_present" in result2.failed_checks


def test_verifier_detects_hidden_duplicate_refund_for_same_order(store: RuntimeStore) -> None:
    kb = KnowledgeBase.from_directory(DATA_DIR / "rag")
    verifier = IndependentVerifier(store, kb)
    key = "idem_test_primary"
    store.apply_refund(
        run_id="run-unit",
        idempotency_key=key,
        order_id="ORD-1001",
        ticket_id="T-1001",
        amount_cents=12900,
        reason="到货破损",
    )
    # A second refund with a different idempotency key (e.g. a broken retry path) changes the order balance.
    store.apply_refund(
        run_id="run-unit",
        idempotency_key="idem_test_rogue",
        order_id="ORD-1001",
        ticket_id="T-1001",
        amount_cents=1000,
        reason="重复退款",
    )
    cp = _checkpoint(citations=True)
    cp.result["write_idempotency_keys"] = [key]
    result = verifier.verify(cp)
    assert result.passed is False
    assert "order_refunded_cents" in result.failed_checks
    assert "ledger_sum_equals_order_refunded" not in result.failed_checks
    assert "refund_side_effect_count" in result.failed_checks


def test_verification_result_helpers() -> None:
    result = VerificationResult(passed=False, failed_checks=["a"], summary="bad")
    assert failed_verification_details(result) == []
