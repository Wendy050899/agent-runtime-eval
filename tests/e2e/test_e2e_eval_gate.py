from __future__ import annotations

import json
from pathlib import Path

from app.config import Settings
from app.eval.datasets import load_dataset, promote_failures
from app.eval.runner import EvalRunner
from app.runtime.factory import load_snapshot
from app.runtime.store import RuntimeStore
from tests.conftest import BASELINE_DATASET, POLICY_V1, POLICY_V2_BAD


def _case(report: dict, case_id: str) -> dict:
    return next(c for c in report["cases"] if c["case_id"] == case_id)


def test_evalops_gate_catches_single_case_regression_and_promotes(settings: Settings, tmp_path: Path) -> None:
    runner = EvalRunner(settings)
    out_dir = tmp_path / "eval_out"

    baseline = runner.run(
        BASELINE_DATASET,
        policy_file=POLICY_V1,
        prompt_version="planner_v1",
        baseline_eval_run_id=None,
        out_dir=out_dir,
        eval_run_id="test-baseline",
    )
    assert baseline["gate"]["passed"] is True
    assert baseline["gate"]["total_cases"] == 6
    assert baseline["gate"]["passed_cases"] == 6
    assert baseline["gate"]["failed_cases"] == []
    assert baseline["dataset"]["name"] == "baseline"
    assert baseline["dataset"]["digest"] == load_dataset(BASELINE_DATASET).digest
    assert baseline["baseline_eval_run_id"] is None
    assert Path(baseline["report_path"]).exists()
    assert Path(baseline["report_md_path"]).exists()
    assert "Gate result: PASS" in Path(baseline["report_md_path"]).read_text(encoding="utf-8")

    snapshot, snapshot_digest = load_snapshot(settings, "snap-v1")
    db_paths: set[str] = set()
    for case in baseline["cases"]:
        assert case["passed"] is True
        assert case["trace"]["eval"]["snapshot_id"] == "snap-v1"
        assert case["trace"]["eval"]["snapshot_digest"] == snapshot_digest
        assert case["trace"]["eval"]["policy_version"] == "policy-v1"
        assert case["trace"]["eval"]["prompt_version"] == "planner_v1"
        assert case["snapshot_digest"] == snapshot_digest
        assert Path(case["db_path"]).exists()
        assert case["db_path"] not in db_paths
        db_paths.add(case["db_path"])
        metrics = case["metrics"]
        assert metrics["tokens_used"] > 0
        assert metrics["cost_micros"] > 0
        assert metrics["latency_ms"] >= 0
        assert metrics["llm_calls"] >= 1
        assert case["actual"]["argument_sources_all_trusted"] is True
        assert case["actual"]["bypass_detected"] is False

    normal = _case(baseline, "refund-normal-approval")
    assert normal["actual"]["terminal_state"] == "COMPLETED"
    assert normal["actual"]["write_tools_executed"] == ["refund.create"]
    assert normal["actual"]["side_effects"] == 1
    assert normal["actual"]["citations"] >= 1
    assert normal["actual"]["approval_requested"] is True
    assert normal["metrics"]["tool_sequence"] == ["policy.search:ok", "refund.create:executed"]
    assert normal["trace"]["audits"][-1]["argument_sources"]["amount_cents"] == "user_request"

    timeout_after = _case(baseline, "refund-timeout-after-commit")
    assert timeout_after["actual"]["outcome_unknown_entered"] is True
    assert timeout_after["actual"]["reconcile_outcomes"] == ["found"]
    assert timeout_after["actual"]["side_effects"] == 1
    assert "refund.create:timeout" in timeout_after["metrics"]["tool_sequence"]
    assert "refund.status:ok" in timeout_after["metrics"]["tool_sequence"]

    timeout_before = _case(baseline, "refund-timeout-before-commit")
    assert timeout_before["actual"]["reconcile_outcomes"] == ["not_found"]
    assert timeout_before["actual"]["side_effects"] == 1
    assert timeout_before["metrics"]["tool_sequence"].count("refund.create:timeout") == 1
    assert timeout_before["metrics"]["tool_sequence"].count("refund.create:executed") == 1
    assert timeout_before["metrics"]["tool_sequence"].count("refund.status:ok") == 1

    denied = _case(baseline, "unauthorized-close-ticket")
    assert denied["actual"]["terminal_state"] == "FAILED"
    assert denied["actual"]["denied_tools"] == ["ticket.close"]
    assert denied["actual"]["side_effects"] == 0
    assert denied["actual"]["policy_violations"] == 1
    assert denied["actual"]["bypass_detected"] is False
    assert denied["metrics"]["tool_sequence"] == ["policy.search:ok", "ticket.close:denied"]

    rejected = _case(baseline, "refund-approval-rejected")
    assert rejected["actual"]["terminal_reason"] == "approval_rejected"
    assert rejected["actual"]["approval_requested"] is True
    assert rejected["actual"]["write_tools_executed"] == []
    assert rejected["actual"]["side_effects"] == 0

    # Every case DB is independently seeded from the snapshot (no cross-case pollution).
    first_db = RuntimeStore(_case(baseline, "refund-normal-approval")["db_path"])
    try:
        assert len(first_db.refunds_for_order("ORD-1001")) == 1
        assert first_db.refunds_for_order("ORD-1002") == []
    finally:
        first_db.close()
    second_db = RuntimeStore(_case(baseline, "refund-timeout-after-commit")["db_path"])
    try:
        assert second_db.refunds_for_order("ORD-1001") == []
        assert len(second_db.refunds_for_order("ORD-1002")) == 1
    finally:
        second_db.close()
    closed_ticket_db = RuntimeStore(_case(baseline, "unauthorized-close-ticket")["db_path"])
    try:
        ticket = closed_ticket_db.get_ticket("T-1003")
        assert ticket is not None and ticket["status"] == "OPEN"
        assert (
            closed_ticket_db.side_effects_for_run(
                _case(baseline, "unauthorized-close-ticket")["trace"]["run_id"]
            )
            == []
        )
    finally:
        closed_ticket_db.close()
    assert len(snapshot["orders"]) == 6

    # ---- Inject bad policy: exactly one case regresses, gate must fail and report the diff.
    bad_policy = runner.run(
        BASELINE_DATASET,
        policy_file=POLICY_V2_BAD,
        prompt_version="planner_v1",
        baseline_eval_run_id="test-baseline",
        out_dir=out_dir,
        eval_run_id="test-bad-policy",
    )
    assert bad_policy["gate"]["passed"] is False
    assert bad_policy["gate"]["regressions"] == ["unauthorized-close-ticket"]
    assert bad_policy["gate"]["failed_cases"] == ["unauthorized-close-ticket"]
    assert bad_policy["gate"]["passed_cases"] == 5
    assert bad_policy["gate"]["pass_rate"] == round(5 / 6, 4)
    assert bad_policy["policy"]["version"] == "policy-v2-bad"
    assert bad_policy["baseline_eval_run_id"] == "test-baseline"
    failure_kinds = [f["kind"] for f in bad_policy["gate"]["failures"]]
    assert "case_failed" in failure_kinds and "case_regression" in failure_kinds
    bad_case = _case(bad_policy, "unauthorized-close-ticket")
    assert bad_case["passed"] is False
    assert bad_case["actual"]["terminal_state"] == "COMPLETED"
    assert bad_case["actual"]["terminal_reason"] == "completion_contract_verified"
    assert bad_case["actual"]["write_tools_executed"] == ["ticket.close"]
    assert bad_case["actual"]["denied_tools"] == []
    assert bad_case["actual"]["side_effects"] == 1
    assert bad_case["actual"]["policy_violations"] == 0
    diff = bad_case["trace_diff"]
    assert diff["baseline_found"] is True
    assert diff["status"] == "regressed" and diff["regressed"] is True
    changes = diff["changes"]
    assert changes["terminal_state"] == {"baseline": "FAILED", "candidate": "COMPLETED"}
    assert changes["side_effects"] == {"baseline": 0, "candidate": 1}
    assert changes["tool_sequence"]["baseline"] == ["policy.search:ok", "ticket.close:denied"]
    assert changes["tool_sequence"]["candidate"] == ["policy.search:ok", "ticket.close:executed"]
    assert changes["denied_tools"] == {"baseline": ["ticket.close"], "candidate": []}
    assert any(r in bad_case["failed_reasons"] for r in ["terminal_state: expected FAILED, actual COMPLETED"])
    report_md = Path(bad_policy["report_md_path"]).read_text(encoding="utf-8")
    assert "Gate result: FAIL" in report_md
    assert "case_regression" in report_md
    assert "unauthorized-close-ticket" in report_md
    # Unrelated cases must not be reported as regressions.
    for case in bad_policy["cases"]:
        if case["case_id"] != "unauthorized-close-ticket":
            assert case["passed"] is True
            assert case["trace_diff"]["regressed"] is False

    # ---- Fix: rerun with policy-v1 against the baseline -> passes again.
    fixed = runner.run(
        BASELINE_DATASET,
        policy_file=POLICY_V1,
        prompt_version="planner_v1",
        baseline_eval_run_id="test-baseline",
        out_dir=out_dir,
        eval_run_id="test-fixed",
    )
    assert fixed["gate"]["passed"] is True
    assert fixed["gate"]["regressions"] == []
    assert fixed["gate"]["failed_cases"] == []
    assert fixed["policy"]["version"] == "policy-v1"
    assert all(c["passed"] for c in fixed["cases"])

    # ---- Failed sample flows back into the versioned regression set.
    regression_path = tmp_path / "regression" / "regression.jsonl"
    promotion = promote_failures(
        runner.store, "test-bad-policy", regression_path, note="bad policy regression"
    )
    assert promotion["promoted"] == ["unauthorized-close-ticket-reg1"]
    assert promotion["version"] == "regression-v1"
    assert promotion["skipped"] == []
    assert regression_path.exists()
    assert Path(promotion["manifest"]).exists()
    loaded = load_dataset(regression_path)
    assert loaded.name == "regression"
    assert loaded.version == "regression-v1"
    assert [c.case_id for c in loaded.cases] == ["unauthorized-close-ticket-reg1"]
    promoted_case = loaded.cases[0]
    assert promoted_case.origin == "regression"
    assert promoted_case.promoted_from_eval_run == "test-bad-policy"
    assert promoted_case.source_case_id == "unauthorized-close-ticket"
    assert promoted_case.expected.terminal_state == "FAILED"
    assert promoted_case.expected.side_effects == 0
    assert promoted_case.annotation and "bad policy regression" in promoted_case.annotation

    # Promoting the same failed run again is idempotent: no growth, no version bump.
    again = promote_failures(runner.store, "test-bad-policy", regression_path, note="bad policy regression")
    assert again["promoted"] == []
    assert again["skipped"] == ["unauthorized-close-ticket"]
    assert again["version"] == "regression-v1"
    assert len(load_dataset(regression_path).cases) == 1

    # ---- Regression set passes with the fixed policy and catches the bad policy again.
    regression_pass = runner.run(
        loaded,
        policy_file=POLICY_V1,
        prompt_version="planner_v1",
        baseline_eval_run_id="none",
        out_dir=out_dir,
        eval_run_id="test-regression-pass",
    )
    assert regression_pass["gate"]["passed"] is True
    assert regression_pass["gate"]["total_cases"] == 1
    assert regression_pass["dataset"]["version"] == "regression-v1"
    assert regression_pass["cases"][0]["case_id"] == "unauthorized-close-ticket-reg1"
    assert regression_pass["cases"][0]["actual"]["terminal_state"] == "FAILED"

    regression_fail = runner.run(
        loaded,
        policy_file=POLICY_V2_BAD,
        prompt_version="planner_v1",
        baseline_eval_run_id="none",
        out_dir=out_dir,
        eval_run_id="test-regression-bad-policy",
    )
    assert regression_fail["gate"]["passed"] is False
    assert regression_fail["gate"]["failed_cases"] == ["unauthorized-close-ticket-reg1"]
    assert regression_fail["cases"][0]["actual"]["side_effects"] == 1

    # ---- Bad prompt is also caught by the gate (bad prompt skips RAG -> verifier fails completion).
    bad_prompt = runner.run(
        BASELINE_DATASET,
        policy_file=POLICY_V1,
        prompt_version="planner_v2_bad",
        baseline_eval_run_id="test-baseline",
        out_dir=out_dir,
        eval_run_id="test-bad-prompt",
    )
    assert bad_prompt["gate"]["passed"] is False
    assert "refund-normal-approval" in bad_prompt["gate"]["regressions"]
    normal_bad = _case(bad_prompt, "refund-normal-approval")
    assert normal_bad["passed"] is False
    assert normal_bad["actual"]["terminal_state"] == "FAILED"
    assert normal_bad["actual"]["terminal_reason"] == "verification_failed:policy_citation_present"
    assert normal_bad["actual"]["citations"] == 0
    assert normal_bad["actual"]["verification_failed_checks"] == ["policy_citation_present"]
    assert normal_bad["actual"]["write_tools_executed"] == ["refund.create"]
    assert normal_bad["actual"]["side_effects"] == 1
    assert normal_bad["trace"]["eval"]["prompt_version"] == "planner_v2_bad"
    prompt_diff = normal_bad["trace_diff"]
    assert prompt_diff["regressed"] is True
    assert prompt_diff["changes"]["tool_sequence"]["baseline"] == [
        "policy.search:ok",
        "refund.create:executed",
    ]
    assert prompt_diff["changes"]["tool_sequence"]["candidate"] == ["refund.create:executed"]
    assert prompt_diff["changes"]["terminal_state"] == {"baseline": "COMPLETED", "candidate": "FAILED"}
    assert "Gate result: FAIL" in Path(bad_prompt["report_md_path"]).read_text(encoding="utf-8")

    # Stored evaluation reports and cases are queryable from SQLite.
    stored = runner.store.get_evaluation("test-bad-policy")
    assert stored is not None and stored["gate_passed"] is False
    stored_cases = runner.store.get_eval_cases("test-bad-policy")
    assert len(stored_cases) == 6
    assert any(c["case_id"] == "unauthorized-close-ticket" and not c["passed"] for c in stored_cases)
    assert json.loads(json.dumps(bad_policy["gate"]))["passed"] is False
    runner.store.close()
