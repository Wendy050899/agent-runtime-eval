from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import typer

from app.config import Settings
from app.domain.enums import ApprovalStatus, RunState, is_terminal
from app.domain.errors import AgentRuntimeError
from app.domain.models import FaultSpec, RunCheckpoint, RunRequest
from app.eval.datasets import promote_failures
from app.eval.runner import EvalRunner
from app.logging_config import configure_logging
from app.observability import compute_metrics
from app.runtime.engine import CrashHook, RuntimeEngine
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.store import RuntimeStore, create_store

app = typer.Typer(add_completion=False, help="agent-runtime-eval CLI: runs, approvals, traces, EvalOps gate.")
eval_app = typer.Typer(
    add_completion=False, help="EvalOps dataset execution, gate inspection and failure promotion."
)
app.add_typer(eval_app, name="eval")


# ---------------------------------------------------------------------- helpers
def make_settings(
    *,
    db: Path | None = None,
    policy_file: str | None = None,
    prompt_version: str | None = None,
    data_dir: Path | None = None,
    artifacts_dir: Path | None = None,
) -> Settings:
    base = Settings.from_env()
    updates: dict[str, Any] = {}
    if db is not None:
        updates["db_path"] = Path(db)
    if policy_file is not None:
        updates["policy_file"] = Path(policy_file)
    if prompt_version is not None:
        updates["prompt_version"] = prompt_version
    if data_dir is not None:
        updates["data_dir"] = Path(data_dir)
    if artifacts_dir is not None:
        updates["artifacts_dir"] = Path(artifacts_dir)
    settings = replace(base, **updates) if updates else base
    settings.ensure_dirs()
    return settings


def run_summary(store: RuntimeStore, run_id: str) -> dict[str, Any]:
    cp = store.get_run(run_id)
    pending_approval = None
    if cp.pending_approval_id:
        try:
            pending_approval = store.get_approval(cp.pending_approval_id).model_dump(mode="json")
        except AgentRuntimeError:
            pending_approval = None
    latency_ms = (
        round((cp.finished_at - cp.started_at) * 1000.0, 3)
        if cp.finished_at is not None and cp.started_at
        else None
    )
    payload: dict[str, Any] = {
        "run_id": cp.run_id,
        "state": cp.state,
        "terminal": is_terminal(RunState(cp.state)),
        "terminal_reason": cp.terminal_reason,
        "version": cp.version,
        "user_message": cp.user_message,
        "policy_version": cp.policy_version,
        "prompt_version": cp.prompt_version,
        "usage": cp.usage.model_dump(mode="json"),
        "latency_ms": latency_ms,
        "pending_approval_id": cp.pending_approval_id,
        "pending_approval": pending_approval,
        "pending_action": cp.pending_action.model_dump(mode="json") if cp.pending_action else None,
        "outcome_unknown_entered": cp.outcome_unknown_entered,
        "citations": cp.citations,
        "verification": cp.verification.model_dump(mode="json") if cp.verification else None,
        "result": cp.result,
        "observations": [o.model_dump(mode="json") for o in cp.observations],
        "side_effects": store.side_effects_for_run(run_id),
    }
    if pending_approval is not None:
        payload["approval_id"] = pending_approval["approval_id"]
    return payload


def emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=True, indent=2, default=str))
        return
    typer.echo(f"run_id: {payload.get('run_id')}")
    typer.echo(f"state: {payload.get('state')}  terminal_reason: {payload.get('terminal_reason')}")
    approval = payload.get("pending_approval")
    if approval:
        typer.echo(
            f"approval: {approval.get('approval_id')} status={approval.get('status')} "
            f"tool={approval.get('tool_name')} args_digest={approval.get('args_digest', '')[:16]}..."
        )
    usage = payload.get("usage", {})
    typer.echo(
        f"usage: steps={usage.get('steps')} llm_calls={usage.get('llm_calls')} tokens={usage.get('tokens_used')} "
        f"cost_micros={usage.get('cost_micros')} tool_calls={usage.get('tool_calls')}"
    )
    verification = payload.get("verification")
    if verification:
        typer.echo(f"verification: passed={verification.get('passed')} summary={verification.get('summary')}")
    typer.echo(f"side_effects: {len(payload.get('side_effects', []))}")
    for obs in payload.get("observations", []):
        typer.echo(f"  - [{obs.get('kind')}] {obs.get('tool_name') or '-'}: {obs.get('summary')}")


def parse_fault(raw: str) -> FaultSpec:
    parts = raw.split(":")
    if len(parts) not in (2, 3):
        raise typer.BadParameter("fault must be 'tool:mode[:fail_count]'")
    tool, mode = parts[0], parts[1]
    fail_count = int(parts[2]) if len(parts) == 3 else 1
    try:
        return FaultSpec(tool=tool, mode=mode, fail_count=fail_count)
    except Exception as exc:
        raise typer.BadParameter(f"invalid fault spec: {exc}") from exc


def _crash_hook(crash_after_state: str | None) -> CrashHook | None:
    if not crash_after_state:
        return None
    target = crash_after_state.upper()

    def _hook(state: str, _cp: RunCheckpoint) -> None:
        if state.upper() == target:
            # Simulates an abrupt process death right after the checkpoint was persisted.
            os._exit(42)

    return _hook


def _build(
    settings: Settings, *, seed: bool = True, crash_after_state: str | None = None
) -> tuple[RuntimeStore, RuntimeEngine]:
    store = create_store(settings)
    if seed:
        ensure_seeded(store, settings)
    engine = build_engine(
        settings,
        store=store,
        policy_file=settings.policy_file,
        prompt_version=settings.prompt_version,
        crash_hook=_crash_hook(crash_after_state),
    )
    return store, engine


# ---------------------------------------------------------------------- run lifecycle commands
@app.command("init-db")
def init_db(
    db: Annotated[Path | None, typer.Option("--db", help="SQLite path (default: DATABASE_PATH)")] = None,
    snapshot: Annotated[str, typer.Option("--snapshot")] = "snap-v1",
) -> None:
    """Create the SQLite schema and seed business state from a versioned snapshot."""
    settings = make_settings(db=db)
    configure_logging(settings.log_level)
    store = create_store(settings)
    digest = ensure_seeded(store, settings, snapshot)
    typer.echo(
        json.dumps(
            {
                "db_path": str(settings.db_path),
                "snapshot": snapshot,
                "snapshot_digest": digest,
                "orders": len(store.list_orders()),
                "tickets": len(store.list_tickets()),
            },
            ensure_ascii=True,
            indent=2,
        )
    )


@app.command("run")
def run_command(
    message: Annotated[str, typer.Argument(help="Natural-language user request")],
    intent: Annotated[str, typer.Option("--intent")] = "refund",
    order_id: Annotated[str | None, typer.Option("--order-id")] = None,
    ticket_id: Annotated[str | None, typer.Option("--ticket-id")] = None,
    customer_id: Annotated[str | None, typer.Option("--customer-id")] = None,
    amount_cents: Annotated[int | None, typer.Option("--amount-cents")] = None,
    reason: Annotated[str | None, typer.Option("--reason")] = None,
    role: Annotated[str, typer.Option("--role")] = "refund_agent",
    fault: Annotated[list[str] | None, typer.Option("--fault", help="tool:mode[:count], repeatable")] = None,
    auto_approve: Annotated[bool, typer.Option("--auto-approve")] = False,
    reject_approval: Annotated[bool, typer.Option("--reject-approval")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
    policy_file: Annotated[str | None, typer.Option("--policy-file")] = None,
    prompt_version: Annotated[str | None, typer.Option("--prompt-version")] = None,
    crash_after_state: Annotated[str | None, typer.Option("--crash-after-state", hidden=True)] = None,
) -> None:
    """Create a run and advance it until it is terminal or waiting for approval."""
    settings = make_settings(db=db, policy_file=policy_file, prompt_version=prompt_version)
    configure_logging(settings.log_level)
    store, engine = _build(settings, crash_after_state=crash_after_state)
    faults = [parse_fault(item) for item in (fault or [])]
    request = RunRequest(
        intent=intent,
        user_message=message,
        order_id=order_id,
        ticket_id=ticket_id,
        customer_id=customer_id,
        amount_cents=amount_cents,
        reason=reason,
        role=role,
        faults=faults,
    )
    cp = engine.run_request(request)
    decisions: list[dict[str, Any]] = []
    if auto_approve or reject_approval:
        guard = 0
        while cp.state == RunState.WAITING_APPROVAL.value and guard < 5:
            approval = store.get_latest_approval(cp.run_id)
            if approval is None:
                break
            decision = ApprovalStatus.REJECTED if reject_approval else ApprovalStatus.APPROVED
            engine.decide_approval(
                run_id=cp.run_id,
                approval_id=approval.approval_id,
                decision=decision,
                approver="cli_supervisor",
                note="auto decision by CLI flag",
            )
            decisions.append({"approval_id": approval.approval_id, "decision": decision.value})
            cp = engine.resume(cp.run_id)
            guard += 1
    payload = run_summary(store, cp.run_id)
    payload["auto_decisions"] = decisions
    emit(payload, as_json)


@app.command("show")
def show_command(
    run_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store = create_store(settings)
    emit(run_summary(store, run_id), as_json)


@app.command("approve")
def approve_command(
    run_id: Annotated[str, typer.Argument()],
    approval_id: Annotated[str, typer.Argument()],
    approver: Annotated[str, typer.Option("--approver")] = "supervisor",
    note: Annotated[str, typer.Option("--note")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    configure_logging(settings.log_level)
    store, engine = _build(settings)
    record = engine.decide_approval(
        run_id=run_id,
        approval_id=approval_id,
        decision=ApprovalStatus.APPROVED,
        approver=approver,
        note=note,
    )
    payload = {"approval": record.model_dump(mode="json"), "run": run_summary(store, run_id)}
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=True, indent=2, default=str))
    else:
        typer.echo(f"approval {record.approval_id} status={record.status} approver={record.approver}")
        emit(payload["run"], False)


@app.command("reject")
def reject_command(
    run_id: Annotated[str, typer.Argument()],
    approval_id: Annotated[str, typer.Argument()],
    approver: Annotated[str, typer.Option("--approver")] = "supervisor",
    note: Annotated[str, typer.Option("--note")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    configure_logging(settings.log_level)
    store, engine = _build(settings)
    record = engine.decide_approval(
        run_id=run_id,
        approval_id=approval_id,
        decision=ApprovalStatus.REJECTED,
        approver=approver,
        note=note,
    )
    payload = {"approval": record.model_dump(mode="json"), "run": run_summary(store, run_id)}
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=True, indent=2, default=str))
    else:
        typer.echo(f"approval {record.approval_id} status={record.status} approver={record.approver}")
        emit(payload["run"], False)


@app.command("resume")
def resume_command(
    run_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
    policy_file: Annotated[str | None, typer.Option("--policy-file")] = None,
    crash_after_state: Annotated[
        str | None,
        typer.Option("--crash-after-state", help="Test hook: os._exit(42) after persisting this state"),
    ] = None,
) -> None:
    """Resume a run from its persisted checkpoint, validating approval binding and budget."""
    settings = make_settings(db=db, policy_file=policy_file)
    configure_logging(settings.log_level)
    store, engine = _build(settings, crash_after_state=crash_after_state)
    cp = engine.resume(run_id)
    emit(run_summary(store, cp.run_id), as_json)


@app.command("cancel")
def cancel_command(
    run_id: Annotated[str, typer.Argument()],
    actor: Annotated[str, typer.Option("--actor")] = "cli_user",
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store, engine = _build(settings)
    cp = engine.cancel(run_id, actor=actor)
    emit(run_summary(store, cp.run_id), as_json)


@app.command("trace")
def trace_command(
    run_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store = create_store(settings)
    trace = store.export_trace(run_id)
    if as_json:
        typer.echo(json.dumps(trace, ensure_ascii=True, indent=2, default=str))
        return
    typer.echo(f"run_id: {run_id} state: {trace['state']} reason: {trace['terminal_reason']}")
    for event in trace["events"]:
        typer.echo(
            f"  #{event['seq']:02d} {event['event_type']} {json.dumps(event['payload'], ensure_ascii=True, default=str)[:220]}"
        )
    typer.echo("audits:")
    for audit in trace["audits"]:
        typer.echo(
            f"  audit#{audit['id']} tool={audit['tool_name']} kind={audit['kind']} decision={audit['policy_decision']} "
            f"reason={audit['policy_reason']} attempted={audit['attempted']} denied={audit['denied']} "
            f"outcome={audit['outcome']} sources={json.dumps(audit['argument_sources'], ensure_ascii=True)}"
        )
    typer.echo(
        f"approvals: {len(trace['approvals'])}  llm_calls: {len(trace['llm_calls'])}  rag_hits: {len(trace['rag_hits'])}  side_effects: {len(trace['side_effects'])}"
    )


@app.command("metrics")
def metrics_command(
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store = create_store(settings)
    payload = compute_metrics(store)
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=True, indent=2, default=str))
        return
    runs = payload["runs"]
    evals = payload["evals"]
    typer.echo(
        f"runs: total={runs['total']} states={runs['by_state']} failure_rate={runs['failure_rate']} p95_latency_ms={runs['p95_latency_ms']}"
    )
    typer.echo(
        f"runs usage: tokens={runs['total_tokens']} cost_micros={runs['total_cost_micros']} avg_cost={runs['avg_cost_micros_per_run']}"
    )
    typer.echo(
        f"evals: total={evals['total_evaluations']} passed={evals['passed_evaluations']} latest={evals['latest_eval_run_id']} "
        f"gate={evals['latest_gate_passed']} pass_rate={evals['latest_pass_rate']} "
        f"avg_tokens_per_case={evals['latest_avg_tokens_per_case']} avg_cost_per_case={evals['latest_avg_cost_micros_per_case']}"
    )


@app.command("serve")
def serve_command(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8000,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Start the FastAPI service."""
    import uvicorn

    from app.api.app import create_app

    settings = make_settings(db=db)
    configure_logging(settings.log_level)
    uvicorn.run(create_app(settings), host=host, port=port, log_level="info")


@app.command("demo")
def demo_command(
    artifacts_dir: Annotated[Path, typer.Option("--artifacts-dir")] = Path("artifacts/demo"),
) -> None:
    """Run the four end-to-end proof paths and write a summary report."""
    from app.cli.demo import run_demo

    result = run_demo(artifacts_dir)
    raise typer.Exit(code=0 if result["passed"] else 1)


# ---------------------------------------------------------------------- eval subcommands
@eval_app.command("run")
def eval_run_command(
    dataset: Annotated[str, typer.Option("--dataset")] = "data/eval/baseline.jsonl",
    policy_file: Annotated[str | None, typer.Option("--policy-file")] = None,
    prompt_version: Annotated[str | None, typer.Option("--prompt-version")] = None,
    baseline: Annotated[
        str | None,
        typer.Option("--baseline", help="eval run id, 'latest' (latest passed on dataset) or 'none'"),
    ] = "latest",
    out_dir: Annotated[Path | None, typer.Option("--out-dir")] = None,
    gate_config: Annotated[Path | None, typer.Option("--gate-config")] = None,
    eval_run_id: Annotated[str | None, typer.Option("--eval-run-id", hidden=True)] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Run a dataset in isolated snapshots and enforce the per-case + threshold gate. Exit 1 on gate failure."""
    settings = make_settings(db=db, prompt_version=prompt_version)
    configure_logging(settings.log_level)
    runner = EvalRunner(settings)
    report = runner.run(
        dataset,
        policy_file=policy_file,
        prompt_version=prompt_version,
        baseline_eval_run_id=baseline,
        gate_config_path=gate_config,
        out_dir=out_dir,
        eval_run_id=eval_run_id,
    )
    gate = report["gate"]
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "eval_run_id": report["eval_run_id"],
                    "gate": gate,
                    "cases": [
                        {
                            "case_id": c["case_id"],
                            "passed": c["passed"],
                            "failed_reasons": c["failed_reasons"],
                            "actual": c["actual"],
                            "metrics": c["metrics"],
                            "trace_diff": c["trace_diff"],
                        }
                        for c in report["cases"]
                    ],
                },
                ensure_ascii=True,
                indent=2,
                default=str,
            )
        )
    else:
        typer.echo(f"eval_run_id: {report['eval_run_id']}")
        typer.echo(
            f"dataset={report['dataset']['name']}@{report['dataset']['version']} digest={report['dataset']['digest'][:16]} "
            f"policy={report['policy']['version']} prompt={report['prompt_version']} baseline={report.get('baseline_eval_run_id')}"
        )
        typer.echo(
            f"GATE: {'PASS' if gate['passed'] else 'FAIL'} pass_rate={gate['pass_rate']} passed={gate['passed_cases']}/{gate['total_cases']} p95_latency_ms={gate['p95_latency_ms']} tokens={gate['total_tokens']} cost_micros={gate['total_cost_micros']}"
        )
        for c in report["cases"]:
            line = f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['case_id']}: {c['actual']['terminal_state']} ({c['actual']['terminal_reason']})"
            typer.echo(line)
            for reason in c["failed_reasons"]:
                typer.echo(f"        - {reason}")
        if gate["failures"]:
            typer.echo("gate failures:")
            for failure in gate["failures"]:
                typer.echo(
                    f"  - {failure['kind']} case={failure.get('case_id')} details={json.dumps(failure['details'], ensure_ascii=True, default=str)}"
                )
        typer.echo(f"report_json: {report['report_path']}")
        typer.echo(f"report_md: {report['report_md_path']}")
    if not gate["passed"]:
        raise typer.Exit(code=1)


@eval_app.command("list")
def eval_list_command(
    limit: Annotated[int, typer.Option("--limit")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store = create_store(settings)
    rows = store.list_evaluations(limit=limit)
    if as_json:
        typer.echo(
            json.dumps(
                {"evaluations": [{k: v for k, v in r.items() if k != "report"} for r in rows]},
                ensure_ascii=True,
                indent=2,
                default=str,
            )
        )
        return
    for row in rows:
        typer.echo(
            f"{row['eval_run_id']} gate={'PASS' if row['gate_passed'] else 'FAIL'} pass_rate={row['pass_rate']} "
            f"cases={row['passed_cases']}/{row['total_cases']} dataset={row['dataset_name']}@{row['dataset_version']} "
            f"policy={row['policy_version']} prompt={row['prompt_version']} baseline={row['baseline_eval_run_id']}"
        )


@eval_app.command("show")
def eval_show_command(
    eval_run_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    settings = make_settings(db=db)
    store = create_store(settings)
    record = store.get_evaluation(eval_run_id)
    if record is None:
        typer.echo(f"eval run not found: {eval_run_id}")
        raise typer.Exit(code=2)
    cases = store.get_eval_cases(eval_run_id)
    if as_json:
        typer.echo(
            json.dumps(
                {"evaluation": {k: v for k, v in record.items() if k != "report"}, "cases": cases},
                ensure_ascii=True,
                indent=2,
                default=str,
            )
        )
        return
    gate = record["report"]["gate"]
    typer.echo(
        f"{eval_run_id}: gate={'PASS' if record['gate_passed'] else 'FAIL'} pass_rate={record['pass_rate']} baseline={record['baseline_eval_run_id']}"
    )
    typer.echo(f"report_json: {record['report_path']}")
    for case in cases:
        typer.echo(
            f"  [{'PASS' if case['passed'] else 'FAIL'}] {case['case_id']} -> {case['actual']['terminal_state']} ({case['actual']['terminal_reason']})"
        )
        diff = case.get("trace_diff") or {}
        if diff.get("changes"):
            typer.echo(
                f"    diff status={diff.get('status')} changes={json.dumps(diff['changes'], ensure_ascii=True, default=str)}"
            )
    for failure in gate.get("failures", []):
        typer.echo(
            f"  gate-failure {failure['kind']} case={failure.get('case_id')} details={json.dumps(failure['details'], ensure_ascii=True, default=str)}"
        )


@eval_app.command("promote")
def eval_promote_command(
    run_id: Annotated[str, typer.Option("--run-id", help="Failed eval run id")],
    out: Annotated[Path, typer.Option("--out")] = Path("data/eval/regression.jsonl"),
    note: Annotated[str, typer.Option("--note")] = "promoted from failed eval",
    as_json: Annotated[bool, typer.Option("--json")] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Annotate failed cases from an eval run and append them to the versioned regression dataset."""
    settings = make_settings(db=db)
    store = create_store(settings)
    try:
        result = promote_failures(store, run_id, out, note)
    except ValueError as exc:
        typer.echo(f"promote failed: {exc}")
        raise typer.Exit(code=2) from exc
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=True, indent=2, default=str))
    else:
        typer.echo(f"regression dataset: {result['output']} version={result['version']}")
        typer.echo(f"promoted: {result['promoted']} skipped: {result['skipped']}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
