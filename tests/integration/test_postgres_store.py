from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path

import pytest

from app.agents.llm import MockLLMClient
from app.config import Settings
from app.domain.enums import ApprovalStatus
from app.domain.errors import RunBusy
from app.eval.runner import EvalRunner
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.pg_store import PostgresRuntimeStore
from app.runtime.store import create_store
from tests.conftest import make_refund_request, make_settings

POSTGRES_URL = os.getenv("TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="TEST_POSTGRES_URL is not configured")


def test_postgres_store_full_flow_chain_and_lease(tmp_path: Path) -> None:
    settings: Settings = make_settings(
        tmp_path, database_backend="postgres", database_url=POSTGRES_URL
    )
    store = create_store(settings)
    try:
        assert isinstance(store, PostgresRuntimeStore)
        with closing(store._connect()) as conn:  # noqa: SLF001 - reset the shared test database
            for table in (
                "runs", "checkpoints", "approvals", "audit_chain_anchors", "tool_audits",
                "llm_calls", "rag_hits", "trace_events", "evaluations", "eval_case_results", "refunds",
                "idempotency_records", "side_effects", "faults", "orders", "tickets",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.commit()
        ensure_seeded(store, settings)
        engine = build_engine(settings, store=store, llm_client=MockLLMClient())
        cp = engine.run_request(make_refund_request())
        assert cp.state == "WAITING_APPROVAL"
        approval = store.get_latest_approval(cp.run_id)
        assert approval is not None
        engine.decide_approval(
            run_id=cp.run_id,
            approval_id=approval.approval_id,
            decision=ApprovalStatus.APPROVED,
            approver="pg_supervisor",
        )
        assert store.acquire_lease(cp.run_id, "pg-other", ttl_seconds=30.0) is True
        with pytest.raises(RunBusy):
            engine.resume(cp.run_id)
        store.release_lease(cp.run_id, "pg-other")
        done = engine.resume(cp.run_id)
        assert done.state == "COMPLETED"
        assert done.terminal_reason == "completion_contract_verified"
        assert len(store.refunds_for_order("ORD-1001")) == 1
        assert len(store.side_effects_for_run(cp.run_id)) == 1
        assert store.verify_audit_chain(cp.run_id)["ok"] is True
        assert store.verify_trace_chain(cp.run_id)["ok"] is True
        assert store.get_run_lease(cp.run_id)["active"] is False  # type: ignore[index]

        # EvalOps report persistence also uses INSERT OR REPLACE on Postgres.
        runner = EvalRunner(settings, store)
        report = runner.run(
            "data/eval/baseline.jsonl",
            policy_file="data/policies/policy-v1.json",
            prompt_version="planner_v1",
            baseline_eval_run_id="none",
            out_dir=tmp_path / "pg_eval",
        )
        assert report["gate"]["passed"] is True
        assert report["gate"]["passed_cases"] == 6
        saved = store.get_evaluation(report["eval_run_id"])
        assert saved is not None and saved["gate_passed"] is True
        assert len(store.get_eval_cases(report["eval_run_id"])) == 6
    finally:
        store.close()
