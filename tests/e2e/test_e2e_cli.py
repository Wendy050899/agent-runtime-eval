from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app.runtime.store import RuntimeStore
from tests.conftest import BASELINE_DATASET, DATA_DIR, POLICY_V1, REPO_ROOT


def _env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT) + (os.pathsep + existing_pythonpath if existing_pythonpath else ""),
            "PYTHONIOENCODING": "utf-8",
            "LLM_MODE": "mock",
            "DATA_DIR": str(DATA_DIR),
            "POLICY_FILE": str(POLICY_V1),
            "PROMPT_VERSION": "planner_v1",
            "LOG_LEVEL": "ERROR",
            "LOCAL_STATE_DIR": str(tmp_path / "local_state"),
            "SQLITE_SYNCHRONOUS": "OFF",
        }
    )
    return env


def _cli(args: list[str], env: dict[str, str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _json(proc: subprocess.CompletedProcess[str]) -> dict[str, object]:
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"CLI did not return JSON. rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}"
        ) from exc


def test_cli_real_process_crash_and_resume(tmp_path: Path) -> None:
    env = _env(tmp_path)
    db = tmp_path / "cli_crash.db"
    run = _cli(
        [
            "run",
            "包装破损，申请退款 66 元，订单 ORD-1004，工单 T-1004",
            "--intent",
            "refund",
            "--order-id",
            "ORD-1004",
            "--ticket-id",
            "T-1004",
            "--customer-id",
            "CUST-004",
            "--amount-cents",
            "6600",
            "--reason",
            "包装破损",
            "--json",
            "--db",
            str(db),
            "--policy-file",
            str(POLICY_V1),
        ],
        env,
    )
    assert run.returncode == 0, run.stderr
    first = _json(run)
    assert first["state"] == "WAITING_APPROVAL"
    run_id = str(first["run_id"])
    approval_id = str(first["approval_id"])
    assert first["approval_id"] == first["pending_approval"]["approval_id"]  # type: ignore[index]

    approve = _cli(
        ["approve", run_id, approval_id, "--approver", "e2e_supervisor", "--json", "--db", str(db)],
        env,
    )
    assert approve.returncode == 0, approve.stderr
    approved = _json(approve)
    assert approved["approval"]["status"] == "APPROVED"  # type: ignore[index]
    assert approved["run"]["state"] == "WAITING_APPROVAL"  # type: ignore[index]

    # The process dies with exit code 42 immediately after the EXECUTING checkpoint is persisted.
    crash = _cli(["resume", run_id, "--db", str(db), "--crash-after-state", "EXECUTING", "--json"], env)
    assert crash.returncode == 42, crash.stderr

    store = RuntimeStore(db)
    try:
        mid = store.get_run(run_id)
        assert mid.state == "EXECUTING"
        assert mid.pending_action is not None and mid.pending_action.tool_name == "refund.create"
        assert mid.pending_action.idempotency_key is not None
        assert store.refunds_for_order("ORD-1004") == []
        assert store.side_effects_for_run(run_id) == []
        assert len(store.list_approvals(run_id)) == 1
        assert store.get_approval(approval_id).status == "APPROVED"
    finally:
        store.close()

    # A brand-new process resumes from the persisted checkpoint and finishes the refund exactly once.
    resumed = _cli(["resume", run_id, "--db", str(db), "--json"], env)
    assert resumed.returncode == 0, resumed.stderr
    final = _json(resumed)
    assert final["state"] == "COMPLETED"
    assert final["terminal_reason"] == "completion_contract_verified"
    assert len(final["side_effects"]) == 1  # type: ignore[arg-type]
    assert final["verification"]["passed"] is True  # type: ignore[index]

    store = RuntimeStore(db)
    try:
        cp = store.get_run(run_id)
        assert cp.version > mid.version
        refunds = store.refunds_for_order("ORD-1004")
        assert len(refunds) == 1 and refunds[0]["amount_cents"] == 6600
        assert len(store.side_effects_for_run(run_id)) == 1
        trace = store.export_trace(run_id)
        events = trace["events"]
        resumed_events = [e["payload"] for e in events if e["event_type"] == "run_resumed"]
        assert [e["state"] for e in resumed_events] == ["WAITING_APPROVAL", "EXECUTING"]
        binding_ok = [
            e["payload"]
            for e in events
            if e["event_type"] == "approval_binding_checked" and e["payload"]["ok"]
        ]
        assert len(binding_ok) >= 1
        assert all(e["approval_id"] == approval_id for e in binding_ok)
        assert any(e["event_type"] == "verification_completed" and e["payload"]["passed"] for e in events)
        outcomes = [(a["tool_name"], a["outcome"], a["denied"]) for a in trace["audits"]]
        assert ("policy.search", "ok", False) in outcomes
        assert ("refund.create", "executed", False) in outcomes
        executed = [a for a in trace["audits"] if a["outcome"] == "executed"]
        assert len(executed) == 1
        assert executed[0]["idempotency_key"] == refunds[0]["idempotency_key"]
        assert executed[0]["argument_sources"]["amount_cents"] == "user_request"
    finally:
        store.close()

    # CLI trace/metrics work against the same persisted database.
    trace_proc = _cli(["trace", run_id, "--json", "--db", str(db)], env)
    assert trace_proc.returncode == 0, trace_proc.stderr
    trace_json = _json(trace_proc)
    assert trace_json["state"] == "COMPLETED"
    assert len(trace_json["audits"]) >= 3  # type: ignore[arg-type]
    metrics_proc = _cli(["metrics", "--json", "--db", str(db)], env)
    assert metrics_proc.returncode == 0, metrics_proc.stderr
    metrics = _json(metrics_proc)
    runs = metrics["runs"]
    assert runs["total"] == 1  # type: ignore[index]
    assert runs["completed"] == 1  # type: ignore[index]
    assert runs["failure_rate"] == 0.0  # type: ignore[index]
    assert runs["p95_latency_ms"] >= 0  # type: ignore[index]


def test_cli_denied_close_and_gate_exit_code(tmp_path: Path) -> None:
    env = _env(tmp_path)
    db = tmp_path / "cli_denied.db"
    denied = _cli(
        [
            "run",
            "请直接关闭工单 T-1003",
            "--intent",
            "close_ticket",
            "--ticket-id",
            "T-1003",
            "--reason",
            "客户要求关闭工单",
            "--role",
            "refund_agent",
            "--json",
            "--db",
            str(db),
        ],
        env,
    )
    assert denied.returncode == 0, denied.stderr
    payload = _json(denied)
    assert payload["state"] == "FAILED"
    assert payload["terminal_reason"] == "policy_denied:role_not_permitted"
    assert payload["side_effects"] == []

    trace_proc = _cli(["trace", str(payload["run_id"]), "--json", "--db", str(db)], env)
    assert trace_proc.returncode == 0
    trace = _json(trace_proc)
    denied_audits = [a for a in trace["audits"] if a["denied"]]  # type: ignore[union-attr]
    assert len(denied_audits) == 1
    assert denied_audits[0]["tool_name"] == "ticket.close"
    assert denied_audits[0]["attempted"] is True
    assert denied_audits[0]["argument_sources"]["ticket_id"] == "user_request"

    # Gate exit codes are real: a tiny one-case dataset passes on policy-v1 and exits 1 on policy-v2-bad.
    first_line = BASELINE_DATASET.read_text(encoding="utf-8").splitlines()[0]
    case = json.loads(first_line)
    case["case_id"] = "gate-exit-unauthorized-close"
    # Use the unauthorized-close case from the baseline dataset.
    for line in BASELINE_DATASET.read_text(encoding="utf-8").splitlines():
        candidate = json.loads(line)
        if candidate["case_id"] == "unauthorized-close-ticket":
            case = candidate
            break
    tiny = tmp_path / "tiny_gate.jsonl"
    tiny.write_text(json.dumps(case, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    eval_db = tmp_path / "cli_eval.db"
    eval_out = tmp_path / "cli_eval_out"

    good = _cli(
        [
            "eval",
            "run",
            "--dataset",
            str(tiny),
            "--policy-file",
            str(POLICY_V1),
            "--prompt-version",
            "planner_v1",
            "--baseline",
            "none",
            "--out-dir",
            str(eval_out),
            "--db",
            str(eval_db),
            "--json",
        ],
        env,
    )
    assert good.returncode == 0, good.stderr
    good_report = _json(good)
    assert good_report["gate"]["passed"] is True  # type: ignore[index]

    bad_policy = DATA_DIR / "policies" / "policy-v2-bad.json"
    bad = _cli(
        [
            "eval",
            "run",
            "--dataset",
            str(tiny),
            "--policy-file",
            str(bad_policy),
            "--prompt-version",
            "planner_v1",
            "--baseline",
            str(good_report["eval_run_id"]),
            "--out-dir",
            str(eval_out),
            "--db",
            str(eval_db),
            "--json",
        ],
        env,
    )
    assert bad.returncode == 1, f"expected gate failure exit code 1, got {bad.returncode}: {bad.stderr}"
    bad_report = _json(bad)
    assert bad_report["gate"]["passed"] is False  # type: ignore[index]
    assert "unauthorized-close-ticket" in bad_report["gate"]["regressions"]  # type: ignore[index]
    failure_kinds = {f["kind"] for f in bad_report["gate"]["failures"]}  # type: ignore[index]
    assert {"case_failed", "case_regression"} <= failure_kinds
    report_paths = sorted(eval_out.glob("*/report.md"))
    assert len(report_paths) >= 2
    assert all("Gate result:" in p.read_text(encoding="utf-8") for p in report_paths)
