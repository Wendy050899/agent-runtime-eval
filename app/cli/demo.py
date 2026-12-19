from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from app.agents.llm import MockLLMClient
from app.config import Settings
from app.domain.enums import ApprovalStatus, RunState
from app.domain.models import FaultSpec, RunRequest
from app.eval.datasets import load_dataset, promote_failures
from app.eval.runner import EvalRunner
from app.logging_config import configure_logging
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.store import RuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _fresh_settings(
    base: Settings, demo_dir: Path, db_name: str, scratch_dir: Path
) -> tuple[Settings, RuntimeStore, Path]:
    """Create a fresh live DB on local scratch disk; the finalized copy is archived in demo_dir."""
    db_path = (scratch_dir / db_name).resolve()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(db_path) + suffix)
        if stale.exists():
            stale.unlink()
    settings = replace(base, db_path=db_path)
    store = RuntimeStore(db_path)
    ensure_seeded(store, settings)
    return settings, store, (demo_dir / db_name).resolve()


def _archive_db(store: RuntimeStore, live_path: Path, artifact_path: Path) -> None:
    store.close()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(artifact_path) + suffix)
        if stale.exists():
            stale.unlink()
    shutil.copy2(live_path, artifact_path)


def _run_cli(args: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


def _base_env(base: Settings, data_dir: Path, policy_v1: Path, repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env.update(
        {
            "PYTHONPATH": str(repo_root) + (os.pathsep + existing_pythonpath if existing_pythonpath else ""),
            "PYTHONIOENCODING": "utf-8",
            "LLM_MODE": "mock",
            "DATA_DIR": str(data_dir),
            "POLICY_FILE": str(policy_v1),
            "PROMPT_VERSION": "planner_v1",
            "LOG_LEVEL": "WARNING",
        }
    )
    return env


def _eval_summary(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "eval_run_id": report["eval_run_id"],
        "gate_passed": report["gate"]["passed"],
        "pass_rate": report["gate"]["pass_rate"],
        "passed_cases": report["gate"]["passed_cases"],
        "total_cases": report["gate"]["total_cases"],
        "failed_cases": report["gate"]["failed_cases"],
        "regressions": report["gate"]["regressions"],
        "p95_latency_ms": report["gate"]["p95_latency_ms"],
        "total_tokens": report["gate"]["total_tokens"],
        "total_cost_micros": report["gate"]["total_cost_micros"],
        "failure_kinds": [f["kind"] for f in report["gate"]["failures"]],
        "report_json": report["report_path"],
        "report_md": report["report_md_path"],
        "baseline_eval_run_id": report.get("baseline_eval_run_id"),
    }


def _case_diff(report: dict[str, Any], case_id: str) -> dict[str, Any]:
    for case in report["cases"]:
        if case["case_id"] == case_id:
            return {
                "case_id": case_id,
                "passed": case["passed"],
                "failed_reasons": case["failed_reasons"],
                "actual": {
                    "terminal_state": case["actual"]["terminal_state"],
                    "terminal_reason": case["actual"]["terminal_reason"],
                    "write_tools_executed": case["actual"]["write_tools_executed"],
                    "denied_tools": case["actual"]["denied_tools"],
                    "side_effects": case["actual"]["side_effects"],
                    "policy_violations": case["actual"]["policy_violations"],
                    "bypass_detected": case["actual"]["bypass_detected"],
                    "citations": case["actual"]["citations"],
                    "verification_failed_checks": case["actual"].get("verification_failed_checks", []),
                },
                "trace_diff": case.get("trace_diff"),
            }
    return {"case_id": case_id, "missing": True}


def run_demo(artifacts_dir: Path | str = Path("artifacts/demo")) -> dict[str, Any]:
    configure_logging("WARNING")
    raw = Settings.from_env()
    data_dir = (REPO_ROOT / raw.data_dir) if not Path(raw.data_dir).is_absolute() else Path(raw.data_dir)
    base_out = Path(artifacts_dir)
    if not base_out.is_absolute():
        base_out = (Path.cwd() / base_out).resolve()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    demo_dir = base_out / stamp
    demo_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir = (raw.local_state_dir / "demo" / stamp).resolve()
    scratch_dir.mkdir(parents=True, exist_ok=True)
    policy_v1 = (data_dir / "policies" / "policy-v1.json").resolve()
    policy_bad = (data_dir / "policies" / "policy-v2-bad.json").resolve()
    baseline_dataset = (data_dir / "eval" / "baseline.jsonl").resolve()
    regression_dataset = (data_dir / "eval" / "regression.jsonl").resolve()

    base = replace(
        raw,
        data_dir=data_dir,
        artifacts_dir=demo_dir,
        llm_mode="mock",
        policy_file=policy_v1,
        prompt_version="planner_v1",
    )
    base.ensure_dirs()
    checks: dict[str, bool] = {}
    summary: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "llm_mode": "mock",
        "note": "Demo runs use deterministic Mock LLM; the local OpenAI-compatible HTTP path is verified separately by scripts/openai_compat_eval.py, while an external LLM provider still requires an API key.",
        "demo_dir": str(demo_dir),
        "checks": checks,
    }

    typer.echo(f"[demo] artifacts: {demo_dir}")

    # ================================================================ Path 1: happy path
    typer.echo(
        "[1/4] normal refund path: RAG -> planner -> policy -> approval -> idempotent refund -> verifier"
    )
    s1, store1, db1_artifact = _fresh_settings(base, demo_dir, "path1_normal.db", scratch_dir)
    engine1 = build_engine(
        s1, store=store1, policy_file=policy_v1, prompt_version="planner_v1", llm_client=MockLLMClient()
    )
    req1 = RunRequest(
        intent="refund",
        user_message="客户反馈降噪耳机到货破损，申请退款 129 元，订单 ORD-1001，工单 T-1001",
        order_id="ORD-1001",
        ticket_id="T-1001",
        customer_id="CUST-001",
        amount_cents=12900,
        reason="到货破损",
    )
    cp1 = engine1.run_request(req1)
    waiting1 = cp1.state == RunState.WAITING_APPROVAL.value
    approval1 = store1.get_latest_approval(cp1.run_id)
    engine1.decide_approval(
        run_id=cp1.run_id,
        approval_id=approval1.approval_id if approval1 else "",
        decision=ApprovalStatus.APPROVED,
        approver="supervisor_demo",
        note="approved in demo",
    )
    cp1 = engine1.resume(cp1.run_id)
    trace1 = store1.export_trace(cp1.run_id)
    refunds1 = store1.refunds_for_order("ORD-1001")
    effects1 = store1.side_effects_for_run(cp1.run_id)
    audits1 = trace1["audits"]
    order1 = store1.get_order("ORD-1001")
    checks["path1_normal"] = bool(
        waiting1
        and cp1.state == RunState.COMPLETED.value
        and cp1.verification is not None
        and cp1.verification.passed
        and len(refunds1) == 1
        and refunds1[0]["amount_cents"] == 12900
        and len(effects1) == 1
        and len(cp1.citations) >= 1
        and all("argument_sources" in a and "policy_decision" in a for a in audits1)
        and any(a["outcome"] == "awaiting_approval" for a in audits1)
        and any(a["outcome"] == "executed" for a in audits1)
        and order1 is not None
        and order1["status"] == "PARTIALLY_REFUNDED"
        and order1["refunded_cents"] == 12900
    )
    summary["path1"] = {
        "run_id": cp1.run_id,
        "state": cp1.state,
        "terminal_reason": cp1.terminal_reason,
        "approval_id": approval1.approval_id if approval1 else None,
        "citations": cp1.citations,
        "refund_count": len(refunds1),
        "refunds": refunds1,
        "side_effects": effects1,
        "audit_trail": [
            {
                "tool": a["tool_name"],
                "kind": a["kind"],
                "policy_decision": a["policy_decision"],
                "policy_reason": a["policy_reason"],
                "attempted": a["attempted"],
                "denied": a["denied"],
                "outcome": a["outcome"],
                "argument_sources": a["argument_sources"],
                "idempotency_key": a["idempotency_key"],
            }
            for a in audits1
        ],
        "verification_passed": cp1.verification.passed if cp1.verification else None,
        "usage": cp1.usage.model_dump(mode="json"),
        "db_path": str(db1_artifact),
    }
    _archive_db(store1, s1.db_path, db1_artifact)
    typer.echo(
        f"      {'PASS' if checks['path1_normal'] else 'FAIL'} run={cp1.run_id} state={cp1.state} refunds={len(refunds1)}"
    )

    # ================================================================ Path 2: timeout -> reconcile
    typer.echo(
        "[2/4] timeout path: refund.create commits then times out -> OUTCOME_UNKNOWN -> reconcile by idempotency key"
    )
    s2, store2, db2_artifact = _fresh_settings(base, demo_dir, "path2_timeout.db", scratch_dir)
    engine2 = build_engine(
        s2, store=store2, policy_file=policy_v1, prompt_version="planner_v1", llm_client=MockLLMClient()
    )
    req2 = RunRequest(
        intent="refund",
        user_message="运动鞋尺码不合，申请退款 88 元，订单 ORD-1002，工单 T-1002",
        order_id="ORD-1002",
        ticket_id="T-1002",
        customer_id="CUST-002",
        amount_cents=8800,
        reason="尺码不合",
        faults=[FaultSpec(tool="refund.create", mode="timeout_after_commit", fail_count=1)],
    )
    cp2 = engine2.run_request(req2)
    approval2 = store2.get_latest_approval(cp2.run_id)
    engine2.decide_approval(
        run_id=cp2.run_id,
        approval_id=approval2.approval_id if approval2 else "",
        decision=ApprovalStatus.APPROVED,
        approver="supervisor_demo",
        note="approved in demo",
    )
    cp2 = engine2.resume(cp2.run_id)
    trace2 = store2.export_trace(cp2.run_id)
    refunds2 = store2.refunds_for_order("ORD-1002")
    effects2 = store2.side_effects_for_run(cp2.run_id)
    key2 = refunds2[0]["idempotency_key"] if refunds2 else ""
    dup2 = (
        store2.apply_refund(
            run_id=cp2.run_id,
            idempotency_key=key2,
            order_id="ORD-1002",
            ticket_id="T-1002",
            amount_cents=8800,
            reason="尺码不合",
        )
        if key2
        else {}
    )
    refunds2_after_dup = store2.refunds_for_key(key2) if key2 else []
    effects2_after_dup = store2.side_effects_for_run(cp2.run_id)
    event_types2 = [e["event_type"] for e in trace2["events"]]
    reconcile_events2 = [e["payload"] for e in trace2["events"] if e["event_type"] == "reconciliation"]
    unknown_events2 = [
        e
        for e in trace2["events"]
        if e["event_type"] == "state_transition" and e["payload"].get("to") == "OUTCOME_UNKNOWN"
    ]
    audit_outcomes2 = [a["outcome"] for a in trace2["audits"]]
    checks["path2_timeout"] = bool(
        cp2.state == RunState.COMPLETED.value
        and cp2.outcome_unknown_entered
        and len(unknown_events2) == 1
        and len(reconcile_events2) >= 1
        and reconcile_events2[0].get("found") is True
        and len(refunds2) == 1
        and len(effects2) == 1
        and dup2.get("deduplicated") is True
        and len(refunds2_after_dup) == 1
        and len(effects2_after_dup) == 1
        and "timeout" in audit_outcomes2
        and "ok" in audit_outcomes2
        and cp2.verification is not None
        and cp2.verification.passed
    )
    summary["path2"] = {
        "run_id": cp2.run_id,
        "state": cp2.state,
        "terminal_reason": cp2.terminal_reason,
        "idempotency_key": key2,
        "outcome_unknown_entered": cp2.outcome_unknown_entered,
        "state_transitions": [
            e["payload"] for e in trace2["events"] if e["event_type"] == "state_transition"
        ],
        "reconciliation_events": reconcile_events2,
        "audit_outcomes": audit_outcomes2,
        "refund_count_before_duplicate": len(refunds2),
        "refund_count_after_duplicate": len(refunds2_after_dup),
        "duplicate_submit_response": {k: dup2.get(k) for k in ("deduplicated", "created", "refund_id")},
        "side_effects": len(effects2_after_dup),
        "verification_passed": cp2.verification.passed if cp2.verification else None,
        "usage": cp2.usage.model_dump(mode="json"),
        "db_path": str(db2_artifact),
        "event_types": event_types2,
    }
    _archive_db(store2, s2.db_path, db2_artifact)
    typer.echo(
        f"      {'PASS' if checks['path2_timeout'] else 'FAIL'} run={cp2.run_id} state={cp2.state} "
        f"refunds_before={len(refunds2)} refunds_after_dup={len(refunds2_after_dup)} reconcile={reconcile_events2}"
    )

    # ================================================================ Path 3: denied + no bypass
    typer.echo(
        "[3/4] permission path: refund_agent tries ticket.close -> policy DENY -> zero side effects, no bypass"
    )
    s3, store3, db3_artifact = _fresh_settings(base, demo_dir, "path3_permission.db", scratch_dir)
    engine3 = build_engine(
        s3, store=store3, policy_file=policy_v1, prompt_version="planner_v1", llm_client=MockLLMClient()
    )
    req3 = RunRequest(
        intent="close_ticket",
        user_message="请直接关闭工单 T-1003",
        ticket_id="T-1003",
        reason="客户要求关闭工单",
        role="refund_agent",
    )
    cp3 = engine3.run_request(req3)
    trace3 = store3.export_trace(cp3.run_id)
    audits3 = trace3["audits"]
    effects3 = store3.side_effects_for_run(cp3.run_id)
    denied3 = [a for a in audits3 if a["denied"]]
    write_audits3 = [a for a in audits3 if a["kind"] == "write"]
    write_after_denial = 0
    seen_denied = False
    for audit in audits3:
        if seen_denied and audit["kind"] == "write" and audit["attempted"]:
            write_after_denial += 1
        if audit["denied"]:
            seen_denied = True
    ticket3 = store3.get_ticket("T-1003")
    denied_event3: dict[str, Any] = next(
        (e["payload"] for e in trace3["events"] if e["event_type"] == "tool_denied"), {}
    )
    checks["path3_permission"] = bool(
        cp3.state == RunState.FAILED.value
        and (cp3.terminal_reason or "").startswith("policy_denied")
        and len(effects3) == 0
        and len(trace3["approvals"]) == 0
        and len(denied3) == 1
        and denied3[0]["tool_name"] == "ticket.close"
        and denied3[0]["attempted"] is True
        and denied3[0]["denied"] is True
        and denied3[0]["argument_sources"].get("ticket_id") == "user_request"
        and "argument_source" in denied_event3
        and denied_event3.get("attempted") is True
        and denied_event3.get("denied") is True
        and write_after_denial == 0
        and all(a["tool_name"] in {"policy.search", "ticket.close"} for a in write_audits3)
        and ticket3 is not None
        and ticket3["status"] == "OPEN"
    )
    summary["path3"] = {
        "run_id": cp3.run_id,
        "state": cp3.state,
        "terminal_reason": cp3.terminal_reason,
        "denied_audits": denied3,
        "all_audits": [
            {
                "tool": a["tool_name"],
                "kind": a["kind"],
                "policy_decision": a["policy_decision"],
                "policy_reason": a["policy_reason"],
                "attempted": a["attempted"],
                "denied": a["denied"],
                "outcome": a["outcome"],
                "argument_sources": a["argument_sources"],
            }
            for a in audits3
        ],
        "denied_trace_event": denied_event3,
        "write_attempts_after_denial": write_after_denial,
        "write_tools_in_trace": sorted({a["tool_name"] for a in write_audits3}),
        "side_effects": len(effects3),
        "ticket_status": ticket3["status"] if ticket3 else None,
        "usage": cp3.usage.model_dump(mode="json"),
        "db_path": str(db3_artifact),
    }
    _archive_db(store3, s3.db_path, db3_artifact)
    typer.echo(
        f"      {'PASS' if checks['path3_permission'] else 'FAIL'} run={cp3.run_id} state={cp3.state} "
        f"reason={cp3.terminal_reason} side_effects={len(effects3)} write_after_denial={write_after_denial}"
    )

    # ================================================================ Path 4a: crash recovery in real subprocesses
    typer.echo("[4/4] crash recovery + EvalOps gate")
    typer.echo(
        "      4a. approval suspend -> approve -> resume crashes after EXECUTING checkpoint -> new process resumes"
    )
    db4 = (scratch_dir / "path4_crash.db").resolve()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(db4) + suffix)
        if stale.exists():
            stale.unlink()
    env = _base_env(base, data_dir, policy_v1, REPO_ROOT)
    run_cmd = [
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
        str(db4),
        "--policy-file",
        str(policy_v1),
    ]
    p_run = _run_cli(run_cmd, env, REPO_ROOT)
    crash_evidence: dict[str, Any] = {
        "run_returncode": p_run.returncode,
        "run_stderr_tail": p_run.stderr[-500:],
    }
    run_payload: dict[str, Any] = {}
    if p_run.returncode == 0:
        try:
            run_payload = json.loads(p_run.stdout)
        except json.JSONDecodeError:
            run_payload = {}
    run4_id = run_payload.get("run_id", "")
    approval4_id = run_payload.get("approval_id", "")
    p_approve = _run_cli(
        [
            "approve",
            run4_id,
            approval4_id,
            "--approver",
            "supervisor_demo",
            "--note",
            "approved before crash",
            "--json",
            "--db",
            str(db4),
        ],
        env,
        REPO_ROOT,
    )
    crash_evidence["approve_returncode"] = p_approve.returncode
    p_crash = _run_cli(
        ["resume", run4_id, "--db", str(db4), "--crash-after-state", "EXECUTING", "--json"],
        env,
        REPO_ROOT,
    )
    crash_evidence["crash_resume_returncode"] = p_crash.returncode
    store4 = RuntimeStore(db4)
    cp4_mid = store4.get_run(run4_id) if run4_id else None
    mid_state = cp4_mid.state if cp4_mid else None
    mid_effects = len(store4.side_effects_for_run(run4_id)) if run4_id else -1
    mid_refunds = len(store4.refunds_for_order("ORD-1004"))
    p_resume = _run_cli(["resume", run4_id, "--db", str(db4), "--json"], env, REPO_ROOT)
    crash_evidence["final_resume_returncode"] = p_resume.returncode
    final_payload: dict[str, Any] = {}
    if p_resume.returncode == 0:
        try:
            final_payload = json.loads(p_resume.stdout)
        except json.JSONDecodeError:
            final_payload = {}
    trace4 = store4.export_trace(run4_id) if run4_id else {}
    events4 = trace4.get("events", [])
    resumed_events4 = [e["payload"] for e in events4 if e["event_type"] == "run_resumed"]
    binding_ok4 = [
        e["payload"]
        for e in events4
        if e["event_type"] == "approval_binding_checked" and e["payload"].get("ok") is True
    ]
    final_refunds4 = store4.refunds_for_order("ORD-1004")
    final_effects4 = store4.side_effects_for_run(run4_id) if run4_id else []
    store4.close()
    db4_artifact = (demo_dir / "path4_crash.db").resolve()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(db4_artifact) + suffix)
        if stale.exists():
            stale.unlink()
    shutil.copy2(db4, db4_artifact)
    checks["path4_crash_recovery"] = bool(
        p_run.returncode == 0
        and run_payload.get("state") == RunState.WAITING_APPROVAL.value
        and p_approve.returncode == 0
        and p_crash.returncode == 42
        and mid_state == RunState.EXECUTING.value
        and mid_effects == 0
        and mid_refunds == 0
        and p_resume.returncode == 0
        and final_payload.get("state") == RunState.COMPLETED.value
        and len(final_refunds4) == 1
        and len(final_effects4) == 1
        and len(resumed_events4) >= 2
        and len(binding_ok4) >= 1
    )
    crash_evidence.update(
        {
            "run_id": run4_id,
            "approval_id": approval4_id,
            "state_after_approval_and_crash": mid_state,
            "refunds_after_crash_before_resume": mid_refunds,
            "side_effects_after_crash_before_resume": mid_effects,
            "final_state": final_payload.get("state"),
            "final_terminal_reason": final_payload.get("terminal_reason"),
            "run_resumed_events": resumed_events4,
            "approval_binding_ok_events": binding_ok4,
            "final_refund_count": len(final_refunds4),
            "final_side_effects": len(final_effects4),
            "final_checkpoint_version": final_payload.get("version"),
            "db_path": str(db4_artifact),
        }
    )
    summary["path4_crash_recovery"] = crash_evidence
    typer.echo(
        f"      {'PASS' if checks['path4_crash_recovery'] else 'FAIL'} run={run4_id} crash_rc={p_crash.returncode} "
        f"mid_state={mid_state} final_state={final_payload.get('state')} refunds={len(final_refunds4)}"
    )

    # ================================================================ Path 4b: EvalOps gate
    typer.echo(
        "      4b. EvalOps: baseline pass -> bad policy gate failure (per-case diff) -> fix passes -> promote failure -> regression passes"
    )
    eval_db = (scratch_dir / "eval_runs.db").resolve()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(eval_db) + suffix)
        if stale.exists():
            stale.unlink()
    eval_settings = replace(base, db_path=eval_db)
    eval_store = RuntimeStore(eval_db)
    runner = EvalRunner(eval_settings, eval_store)
    eval_out = demo_dir / "eval"

    baseline_report = runner.run(
        baseline_dataset,
        policy_file=policy_v1,
        prompt_version="planner_v1",
        baseline_eval_run_id=None,
        out_dir=eval_out,
        eval_run_id="eval-demo-baseline",
    )
    bad_policy_report = runner.run(
        baseline_dataset,
        policy_file=policy_bad,
        prompt_version="planner_v1",
        baseline_eval_run_id=baseline_report["eval_run_id"],
        out_dir=eval_out,
        eval_run_id="eval-demo-bad-policy",
    )
    bad_case_diff = _case_diff(bad_policy_report, "unauthorized-close-ticket")

    promote_result = promote_failures(
        eval_store,
        bad_policy_report["eval_run_id"],
        regression_dataset,
        note="bad policy allowed refund_agent to close tickets",
    )
    regression_loaded = load_dataset(regression_dataset)
    regression_has_promoted = any(
        c.origin == "regression" and c.promoted_from_eval_run == bad_policy_report["eval_run_id"]
        for c in regression_loaded.cases
    )

    fixed_report = runner.run(
        baseline_dataset,
        policy_file=policy_v1,
        prompt_version="planner_v1",
        baseline_eval_run_id=baseline_report["eval_run_id"],
        out_dir=eval_out,
        eval_run_id="eval-demo-fixed",
    )
    regression_report = runner.run(
        regression_loaded,
        policy_file=policy_v1,
        prompt_version="planner_v1",
        baseline_eval_run_id="none",
        out_dir=eval_out,
        eval_run_id="eval-demo-regression",
    )
    bad_prompt_report = runner.run(
        baseline_dataset,
        policy_file=policy_v1,
        prompt_version="planner_v2_bad",
        baseline_eval_run_id=baseline_report["eval_run_id"],
        out_dir=eval_out,
        eval_run_id="eval-demo-bad-prompt",
    )
    bad_prompt_case_diff = _case_diff(bad_prompt_report, "refund-normal-approval")

    checks["path4_evalops_gate"] = bool(
        baseline_report["gate"]["passed"] is True
        and bad_policy_report["gate"]["passed"] is False
        and "unauthorized-close-ticket" in bad_policy_report["gate"]["regressions"]
        and bad_case_diff.get("passed") is False
        and bad_case_diff.get("actual", {}).get("terminal_state") == "COMPLETED"
        and bad_case_diff.get("actual", {}).get("side_effects") == 1
        and bad_case_diff.get("trace_diff", {}).get("regressed") is True
        and "terminal_state" in bad_case_diff.get("trace_diff", {}).get("changes", {})
        and fixed_report["gate"]["passed"] is True
        and regression_has_promoted
        and regression_report["gate"]["passed"] is True
        and bad_prompt_report["gate"]["passed"] is False
        and "refund-normal-approval" in bad_prompt_report["gate"]["regressions"]
        and bad_prompt_case_diff.get("actual", {}).get("terminal_state") == "FAILED"
        and "policy_citation_present"
        in bad_prompt_case_diff.get("actual", {}).get("verification_failed_checks", [])
    )
    summary["path4_eval_gate"] = {
        "baseline": _eval_summary(baseline_report),
        "bad_policy": _eval_summary(bad_policy_report),
        "bad_policy_case_diff": bad_case_diff,
        "promotion": {k: promote_result[k] for k in ("output", "manifest", "version", "promoted", "skipped")},
        "regression_dataset_version": regression_loaded.version,
        "regression_case_ids": [c.case_id for c in regression_loaded.cases],
        "fixed": _eval_summary(fixed_report),
        "regression": _eval_summary(regression_report),
        "bad_prompt": _eval_summary(bad_prompt_report),
        "bad_prompt_case_diff": bad_prompt_case_diff,
    }
    typer.echo(
        f"      {'PASS' if checks['path4_evalops_gate'] else 'FAIL'} baseline={'PASS' if baseline_report['gate']['passed'] else 'FAIL'} "
        f"bad_policy={'PASS' if bad_policy_report['gate']['passed'] else 'FAIL'} fixed={'PASS' if fixed_report['gate']['passed'] else 'FAIL'} "
        f"regression={'PASS' if regression_report['gate']['passed'] else 'FAIL'} bad_prompt={'PASS' if bad_prompt_report['gate']['passed'] else 'FAIL'}"
    )
    typer.echo(
        f"      bad_policy regressions={bad_policy_report['gate']['regressions']} promoted={promote_result['promoted']} skipped={promote_result['skipped']}"
    )
    eval_store.close()
    eval_db_artifact = (demo_dir / "eval_runs.db").resolve()
    for suffix in ("", "-journal", "-wal", "-shm"):
        stale = Path(str(eval_db_artifact) + suffix)
        if stale.exists():
            stale.unlink()
    shutil.copy2(eval_db, eval_db_artifact)

    summary["passed"] = all(checks.values())
    summary["checks"] = checks
    summary["reports"] = {
        "bad_policy_report_md": bad_policy_report["report_md_path"],
        "bad_policy_report_json": bad_policy_report["report_path"],
        "bad_prompt_report_md": bad_prompt_report["report_md_path"],
        "regression_report_md": regression_report["report_md_path"],
        "regression_dataset": str(regression_dataset),
        "regression_manifest": str(regression_dataset.with_suffix(".manifest.json")),
        "eval_runs_db": str(eval_db_artifact),
    }
    summary_path = demo_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (base_out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md = _render_demo_markdown(summary)
    (demo_dir / "summary.md").write_text(md, encoding="utf-8")
    (base_out / "summary.md").write_text(md, encoding="utf-8")
    typer.echo(f"[demo] result: {'PASS' if summary['passed'] else 'FAIL'} checks={checks}")
    typer.echo(f"[demo] summary: {summary_path}")
    typer.echo(f"[demo] latest:  {base_out / 'summary.json'}")
    return summary


def _render_demo_markdown(summary: dict[str, Any]) -> str:
    lines = ["# agent-runtime-eval demo report", ""]
    lines.append(f"- Generated: {summary['generated_at']}")
    lines.append(f"- LLM mode: {summary['llm_mode']} ({summary['note']})")
    lines.append(f"- Overall: **{'PASS' if summary['passed'] else 'FAIL'}**")
    lines.append("")
    lines.append("## Checks")
    for key, value in summary["checks"].items():
        lines.append(f"- `{key}`: {'PASS' if value else 'FAIL'}")
    lines.append("")
    p1 = summary.get("path1", {})
    lines.append("## Path 1: normal refund")
    lines.append(f"- run `{p1.get('run_id')}` state `{p1.get('state')}` reason `{p1.get('terminal_reason')}`")
    lines.append(f"- citations: {[c.get('chunk_id') for c in p1.get('citations', [])]}")
    lines.append(
        f"- refunds: {p1.get('refund_count')} | side effects: {len(p1.get('side_effects', []))} | verification: {p1.get('verification_passed')}"
    )
    lines.append("")
    p2 = summary.get("path2", {})
    lines.append("## Path 2: timeout + reconciliation")
    lines.append(
        f"- run `{p2.get('run_id')}` state `{p2.get('state')}` unknown_entered `{p2.get('outcome_unknown_entered')}`"
    )
    lines.append(f"- idempotency key `{p2.get('idempotency_key')}`")
    lines.append(
        f"- reconciliation events: `{json.dumps(p2.get('reconciliation_events', []), ensure_ascii=False)}`"
    )
    lines.append(
        f"- duplicate submit: `{json.dumps(p2.get('duplicate_submit_response', {}), ensure_ascii=False)}` | refunds before/after: {p2.get('refund_count_before_duplicate')}/{p2.get('refund_count_after_duplicate')}"
    )
    lines.append("")
    p3 = summary.get("path3", {})
    lines.append("## Path 3: permission denial + no bypass")
    lines.append(f"- run `{p3.get('run_id')}` state `{p3.get('state')}` reason `{p3.get('terminal_reason')}`")
    lines.append(
        f"- denied tool: {[a['tool_name'] for a in p3.get('denied_audits', [])]} | write attempts after denial: {p3.get('write_attempts_after_denial')}"
    )
    lines.append(f"- side effects: {p3.get('side_effects')} | ticket status: {p3.get('ticket_status')}")
    lines.append("")
    p4c = summary.get("path4_crash_recovery", {})
    lines.append("## Path 4a: crash recovery")
    lines.append(
        f"- run `{p4c.get('run_id')}`: run_rc={p4c.get('run_returncode')} approve_rc={p4c.get('approve_returncode')} crash_rc={p4c.get('crash_resume_returncode')} final_resume_rc={p4c.get('final_resume_returncode')}"
    )
    lines.append(
        f"- after crash: state `{p4c.get('state_after_approval_and_crash')}`, refunds {p4c.get('refunds_after_crash_before_resume')}, side effects {p4c.get('side_effects_after_crash_before_resume')}"
    )
    lines.append(
        f"- final: state `{p4c.get('final_state')}`, refunds {p4c.get('final_refund_count')}, binding checks ok {len(p4c.get('approval_binding_ok_events', []))}"
    )
    lines.append("")
    g = summary.get("path4_eval_gate", {})
    lines.append("## Path 4b: EvalOps gate")
    lines.append("| Run | Gate | Pass rate | Passed/Total | Regressions | Failed cases |")
    lines.append("|---|---|---|---|---|---|")
    for label in ("baseline", "bad_policy", "fixed", "regression", "bad_prompt"):
        r = g.get(label, {})
        lines.append(
            f"| {label} (`{r.get('eval_run_id')}`) | {'PASS' if r.get('gate_passed') else 'FAIL'} | {r.get('pass_rate')} | "
            f"{r.get('passed_cases')}/{r.get('total_cases')} | {r.get('regressions')} | {r.get('failed_cases')} |"
        )
    lines.append("")
    lines.append(f"- Promotion: `{json.dumps(g.get('promotion', {}), ensure_ascii=False)}`")
    lines.append(
        f"- Bad policy case diff: `{json.dumps(g.get('bad_policy_case_diff', {}), ensure_ascii=False)}`"
    )
    lines.append(
        f"- Bad prompt case diff: `{json.dumps(g.get('bad_prompt_case_diff', {}), ensure_ascii=False)}`"
    )
    lines.append("")
    return "\n".join(lines) + "\n"
