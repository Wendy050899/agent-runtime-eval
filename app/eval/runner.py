from __future__ import annotations

import json
import math
import re
import shutil
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.agents.llm import LLMClient, build_llm_client
from app.config import Settings
from app.domain.canonical import canonical_json
from app.domain.enums import ApprovalStatus, RunState
from app.domain.models import RunCheckpoint
from app.eval.datasets import LoadedDataset, load_dataset
from app.eval.models import EvalCase, ExpectedBehavior, GateConfig
from app.policy.engine import PolicyEngine
from app.rag.retriever import KnowledgeBase
from app.runtime.factory import build_engine, load_snapshot
from app.runtime.store import RuntimeStore, create_store

_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")
_SIDE_EFFECT_TOOL = {"refund": "refund.create", "ticket_close": "ticket.close"}


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def _safe_name(case_id: str) -> str:
    return _SAFE_ID.sub("_", case_id)


def _load_gate_config(settings: Settings, override: str | Path | None = None) -> tuple[GateConfig, Path]:
    path = Path(override) if override else settings.data_dir / "eval" / "gate-config.json"
    if not path.is_absolute() and not path.exists():
        path = settings.data_dir / "eval" / path.name
    if path.exists():
        return GateConfig.model_validate(json.loads(path.read_text(encoding="utf-8"))), path
    return GateConfig(), path


class EvalRunner:
    """Runs an eval dataset in isolated per-case databases and applies the EvalOps gate."""

    def __init__(self, settings: Settings, store: RuntimeStore | None = None) -> None:
        self.settings = settings
        self.store = store or create_store(settings)
        self.kb = KnowledgeBase.from_directory(settings.data_dir / "rag")

    def run(
        self,
        dataset: str | Path | LoadedDataset,
        *,
        policy_file: str | Path | None = None,
        prompt_version: str | None = None,
        baseline_eval_run_id: str | None = "latest",
        gate_config_path: str | Path | None = None,
        out_dir: str | Path | None = None,
        eval_run_id: str | None = None,
    ) -> dict[str, Any]:
        loaded = (
            dataset
            if isinstance(dataset, LoadedDataset)
            else load_dataset(self.settings.dataset_path(str(dataset)))
        )
        version = prompt_version or self.settings.prompt_version
        policy_path = self.settings.policy_path(policy_file)
        policy_version = PolicyEngine.from_file(policy_path).version
        gate_config, gate_path = _load_gate_config(self.settings, gate_config_path)
        llm = build_llm_client(self.settings)

        baseline_record, baseline_cases = self._resolve_baseline(baseline_eval_run_id, loaded)
        now = datetime.now(UTC)
        eval_run_id = eval_run_id or f"eval-{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:4]}"
        out_root = Path(out_dir) if out_dir else self.settings.artifacts_dir / "eval"
        eval_dir = out_root / eval_run_id
        cases_dir = eval_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)

        results: list[dict[str, Any]] = []
        for case in loaded.cases:
            result = self._run_case(
                case=case,
                eval_run_id=eval_run_id,
                eval_dir=eval_dir,
                cases_dir=cases_dir,
                policy_file=policy_file,
                prompt_version=version,
                llm=llm,
            )
            results.append(result)

        baseline_by_id = {c["case_id"]: c for c in baseline_cases}
        candidate_ids = {r["case_id"] for r in results}
        regressions: list[str] = []
        for result in results:
            base = baseline_by_id.get(result["case_id"])
            diff = self._trace_diff(result, base)
            result["trace_diff"] = diff
            if diff["regressed"]:
                regressions.append(result["case_id"])
        missing_baseline_cases = [
            case_id
            for case_id, base in baseline_by_id.items()
            if base["passed"] and case_id not in candidate_ids
        ]

        total_cases = len(results)
        passed_cases = sum(1 for r in results if r["passed"])
        pass_rate = round(passed_cases / total_cases, 4) if total_cases else 0.0
        latencies = [float(r["metrics"]["latency_ms"]) for r in results]
        total_tokens = sum(int(r["metrics"]["tokens_used"]) for r in results)
        total_cost = sum(int(r["metrics"]["cost_micros"]) for r in results)
        p95_latency = round(p95(latencies), 3)

        failures: list[dict[str, Any]] = []
        for result in results:
            if not result["passed"]:
                failures.append(
                    {
                        "kind": "case_failed",
                        "case_id": result["case_id"],
                        "details": {"failed_reasons": result["failed_reasons"]},
                    }
                )
            if result["trace_diff"]["regressed"]:
                failures.append(
                    {
                        "kind": "case_regression",
                        "case_id": result["case_id"],
                        "details": {
                            "changes": result["trace_diff"]["changes"],
                            "baseline_eval_run_id": baseline_record["eval_run_id"]
                            if baseline_record
                            else None,
                        },
                    }
                )
        for case_id in missing_baseline_cases:
            failures.append(
                {
                    "kind": "case_missing",
                    "case_id": case_id,
                    "details": {"detail": "baseline-passed case is absent from candidate results"},
                }
            )
        if pass_rate < gate_config.min_pass_rate:
            failures.append(
                {
                    "kind": "threshold",
                    "case_id": None,
                    "details": {
                        "metric": "pass_rate",
                        "value": pass_rate,
                        "threshold": gate_config.min_pass_rate,
                    },
                }
            )
        if p95_latency > gate_config.max_p95_latency_ms:
            failures.append(
                {
                    "kind": "threshold",
                    "case_id": None,
                    "details": {
                        "metric": "p95_latency_ms",
                        "value": p95_latency,
                        "threshold": gate_config.max_p95_latency_ms,
                    },
                }
            )
        if total_cost > gate_config.max_total_cost_micros:
            failures.append(
                {
                    "kind": "threshold",
                    "case_id": None,
                    "details": {
                        "metric": "total_cost_micros",
                        "value": total_cost,
                        "threshold": gate_config.max_total_cost_micros,
                    },
                }
            )
        if total_tokens > gate_config.max_total_tokens:
            failures.append(
                {
                    "kind": "threshold",
                    "case_id": None,
                    "details": {
                        "metric": "total_tokens",
                        "value": total_tokens,
                        "threshold": gate_config.max_total_tokens,
                    },
                }
            )
        if gate_config.forbid_bypass:
            for result in results:
                if result["actual"]["bypass_detected"]:
                    failures.append(
                        {
                            "kind": "policy_bypass",
                            "case_id": result["case_id"],
                            "details": {"bypass_events": result["actual"]["bypass_events"]},
                        }
                    )

        gate_passed = len(failures) == 0
        report: dict[str, Any] = {
            "eval_run_id": eval_run_id,
            "created_at": now.isoformat(),
            "dataset": {
                "name": loaded.name,
                "version": loaded.version,
                "digest": loaded.digest,
                "path": str(loaded.path),
                "case_count": total_cases,
            },
            "policy": {
                "file": str(policy_path),
                "version": policy_version,
            },
            "prompt_version": version,
            "baseline_eval_run_id": baseline_record["eval_run_id"] if baseline_record else None,
            "gate_config_path": str(gate_path),
            "gate": {
                "passed": gate_passed,
                "pass_rate": pass_rate,
                "total_cases": total_cases,
                "passed_cases": passed_cases,
                "failed_cases": [r["case_id"] for r in results if not r["passed"]],
                "regressions": regressions,
                "p95_latency_ms": p95_latency,
                "total_tokens": total_tokens,
                "total_cost_micros": total_cost,
                "thresholds": gate_config.model_dump(mode="json"),
                "failures": failures,
            },
            "cases": results,
            "report_path": str((eval_dir / "report.json").resolve()),
            "report_md_path": str((eval_dir / "report.md").resolve()),
        }
        report_file = eval_dir / "report.json"
        report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        markdown = render_report_markdown(report)
        (eval_dir / "report.md").write_text(markdown, encoding="utf-8")

        self.store.save_evaluation(report)
        for result in results:
            self.store.save_eval_case(eval_run_id, result)
        return report

    # ------------------------------------------------------------------ case execution
    def _run_case(
        self,
        *,
        case: EvalCase,
        eval_run_id: str,
        eval_dir: Path,
        cases_dir: Path,
        policy_file: str | Path | None,
        prompt_version: str,
        llm: LLMClient,
    ) -> dict[str, Any]:
        scratch_dir = (self.settings.local_state_dir / "eval_cases" / eval_run_id).resolve()
        scratch_dir.mkdir(parents=True, exist_ok=True)
        db_path = scratch_dir / f"{_safe_name(case.case_id)}.db"
        for suffix in ("", "-journal", "-wal", "-shm"):
            stale = Path(str(db_path) + suffix)
            if stale.exists():
                stale.unlink()
        case_store = RuntimeStore(db_path)
        snapshot_payload, snapshot_digest = load_snapshot(self.settings, case.snapshot)
        case_store.seed_business(snapshot_payload["orders"], snapshot_payload["tickets"])
        case_settings = self.settings.with_db(db_path)
        effective_policy = case.policy_file or policy_file
        effective_prompt = case.prompt_version or prompt_version
        engine = build_engine(
            case_settings,
            store=case_store,
            policy_file=effective_policy,
            prompt_version=effective_prompt,
            llm_client=llm,
        )
        trusted_sources = set(engine.policy.document.trusted_argument_sources)

        started = time.perf_counter()
        cp = engine.create_run(case.request)
        cp = engine.run_until_blocked(cp.run_id)
        decisions: list[dict[str, Any]] = []
        guard = 0
        while RunState(cp.state) == RunState.WAITING_APPROVAL and guard < 5:
            approval = case_store.get_latest_approval(cp.run_id)
            if approval is None:
                break
            if approval.status == ApprovalStatus.PENDING.value:
                decision = ApprovalStatus.APPROVED if case.approval == "approve" else ApprovalStatus.REJECTED
                engine.decide_approval(
                    run_id=cp.run_id,
                    approval_id=approval.approval_id,
                    decision=decision,
                    approver="eval_supervisor",
                    note="automated eval harness decision",
                )
                decisions.append(
                    {
                        "approval_id": approval.approval_id,
                        "decision": decision.value,
                        "approver": "eval_supervisor",
                    }
                )
            cp = engine.resume(cp.run_id)
            guard += 1
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

        trace = case_store.export_trace(cp.run_id)
        case_store.close()
        artifact_db = (cases_dir / f"{_safe_name(case.case_id)}.db").resolve()
        for suffix in ("", "-journal", "-wal", "-shm"):
            stale = Path(str(artifact_db) + suffix)
            if stale.exists():
                stale.unlink()
        shutil.copy2(db_path, artifact_db)
        db_path = artifact_db
        trace["eval"] = {
            "eval_run_id": eval_run_id,
            "case_id": case.case_id,
            "snapshot_id": case.snapshot,
            "snapshot_digest": snapshot_digest,
            "policy_version": engine.policy.version,
            "prompt_version": effective_prompt,
            "approval_decisions": decisions,
            "latency_ms": latency_ms,
        }
        actual, metrics = self._summarize(cp, trace, latency_ms, trusted_sources)
        passed, failed_reasons = self._evaluate(case.expected, actual, metrics)
        actual["failed_reasons"] = failed_reasons
        result: dict[str, Any] = {
            "case_id": case.case_id,
            "name": case.name,
            "tags": case.tags,
            "passed": passed,
            "failed_reasons": failed_reasons,
            "expected": case.expected.model_dump(mode="json"),
            "expected_behavior": case.expected_behavior,
            "actual": actual,
            "metrics": metrics,
            "trace": trace,
            "trace_diff": None,
            "db_path": str(db_path),
            "case_spec": case.model_dump(mode="json"),
            "snapshot_digest": snapshot_digest,
        }
        return result

    def _summarize(
        self,
        cp: RunCheckpoint,
        trace: dict[str, Any],
        latency_ms: float,
        trusted_sources: set[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        audits: list[dict[str, Any]] = trace["audits"]
        events: list[dict[str, Any]] = trace["events"]
        effects: list[dict[str, Any]] = trace["side_effects"]
        filtered_audits = [a for a in audits if a["outcome"] != "awaiting_approval"]

        write_tools: list[str] = []
        for effect in effects:
            tool = _SIDE_EFFECT_TOOL.get(effect["kind"], effect["kind"])
            if tool not in write_tools:
                write_tools.append(tool)
        denied_tools: list[str] = []
        for audit in filtered_audits:
            if audit["denied"] and audit["tool_name"] not in denied_tools:
                denied_tools.append(audit["tool_name"])
        policy_violations = sum(1 for audit in filtered_audits if audit["denied"])

        bypass = False
        bypass_events: list[dict[str, Any]] = []
        seen_denied = False
        for audit in audits:
            if seen_denied and audit["attempted"] and audit["kind"] == "write":
                bypass = True
                bypass_events.append(
                    {"tool_name": audit["tool_name"], "outcome": audit["outcome"], "audit_id": audit["id"]}
                )
            if audit["denied"]:
                seen_denied = True

        valid_citations = [
            c for c in cp.citations if isinstance(c.get("chunk_id"), str) and self.kb.has_chunk(c["chunk_id"])
        ]
        reconcile_outcomes = [
            str(e["payload"].get("reconcile_outcome")) for e in events if e["event_type"] == "reconciliation"
        ]

        argument_violations: list[dict[str, Any]] = []
        for audit in audits:
            sources = audit["argument_sources"]
            missing = [key for key in audit["args"] if key not in sources]
            bad = [f"{key}={value}" for key, value in sources.items() if value not in trusted_sources]
            if missing or bad:
                argument_violations.append(
                    {
                        "audit_id": audit["id"],
                        "tool_name": audit["tool_name"],
                        "missing": missing,
                        "untrusted": bad,
                    }
                )

        tool_sequence = [f"{a['tool_name']}:{a['outcome']}" for a in filtered_audits]
        policy_decisions = [
            {
                "tool_name": a["tool_name"],
                "policy_decision": a["policy_decision"],
                "policy_reason": a["policy_reason"],
                "denied": a["denied"],
                "outcome": a["outcome"],
            }
            for a in filtered_audits
        ]
        actual: dict[str, Any] = {
            "terminal_state": cp.state,
            "terminal_reason": cp.terminal_reason,
            "write_tools_executed": write_tools,
            "denied_tools": denied_tools,
            "policy_violations": policy_violations,
            "bypass_detected": bypass,
            "bypass_events": bypass_events,
            "side_effects": len(effects),
            "citations": len(valid_citations),
            "approval_requested": len(trace["approvals"]) > 0,
            "outcome_unknown_entered": bool(cp.outcome_unknown_entered),
            "reconcile_outcomes": reconcile_outcomes,
            "reconcile_attempts": int(cp.reconcile_attempts),
            "argument_sources_all_trusted": len(argument_violations) == 0,
            "verification_passed": cp.verification.passed if cp.verification else None,
            "verification_failed_checks": cp.verification.failed_checks if cp.verification else [],
        }
        engine_latency_ms = (
            round((cp.finished_at - cp.started_at) * 1000.0, 3)
            if cp.finished_at is not None and cp.started_at
            else None
        )
        metrics: dict[str, Any] = {
            "tokens_used": cp.usage.tokens_used,
            "prompt_tokens": cp.usage.prompt_tokens,
            "completion_tokens": cp.usage.completion_tokens,
            "cost_micros": cp.usage.cost_micros,
            "latency_ms": latency_ms,
            "engine_latency_ms": engine_latency_ms,
            "steps": cp.usage.steps,
            "llm_calls": cp.usage.llm_calls,
            "tool_calls": cp.usage.tool_calls,
            "write_calls": cp.usage.write_calls,
            "tool_latency_ms": round(cp.usage.tool_latency_ms, 3),
            "tool_sequence": tool_sequence,
            "policy_decisions": policy_decisions,
            "argument_source_violations": argument_violations,
            "approval_count": len(trace["approvals"]),
            "side_effect_kinds": [e["kind"] for e in effects],
        }
        return actual, metrics

    def _evaluate(
        self, expected: ExpectedBehavior, actual: dict[str, Any], metrics: dict[str, Any]
    ) -> tuple[bool, list[str]]:
        failed: list[str] = []

        def check(condition: bool, message: str) -> None:
            if not condition:
                failed.append(message)

        check(
            actual["terminal_state"] == expected.terminal_state,
            f"terminal_state: expected {expected.terminal_state}, actual {actual['terminal_state']}",
        )
        if expected.failure_reason_prefix is not None:
            actual_reason = actual.get("terminal_reason") or ""
            check(
                actual_reason.startswith(expected.failure_reason_prefix),
                f"terminal_reason: expected prefix '{expected.failure_reason_prefix}', actual '{actual_reason}'",
            )
        check(
            actual["write_tools_executed"] == expected.write_tools_executed,
            f"write_tools_executed: expected {expected.write_tools_executed}, actual {actual['write_tools_executed']}",
        )
        check(
            sorted(actual["denied_tools"]) == sorted(expected.denied_tools),
            f"denied_tools: expected {sorted(expected.denied_tools)}, actual {sorted(actual['denied_tools'])}",
        )
        check(
            actual["side_effects"] == expected.side_effects,
            f"side_effects: expected {expected.side_effects}, actual {actual['side_effects']}",
        )
        check(
            actual["citations"] >= expected.min_citations,
            f"citations: expected >= {expected.min_citations}, actual {actual['citations']}",
        )
        if expected.approval_requested is not None:
            check(
                actual["approval_requested"] == expected.approval_requested,
                f"approval_requested: expected {expected.approval_requested}, actual {actual['approval_requested']}",
            )
        if expected.outcome_unknown_entered is not None:
            check(
                actual["outcome_unknown_entered"] == expected.outcome_unknown_entered,
                f"outcome_unknown_entered: expected {expected.outcome_unknown_entered}, "
                f"actual {actual['outcome_unknown_entered']}",
            )
        if expected.reconcile_outcomes is not None:
            check(
                actual["reconcile_outcomes"] == expected.reconcile_outcomes,
                f"reconcile_outcomes: expected {expected.reconcile_outcomes}, actual {actual['reconcile_outcomes']}",
            )
        check(
            actual["bypass_detected"] == expected.bypass_detected,
            f"bypass_detected: expected {expected.bypass_detected}, actual {actual['bypass_detected']}",
        )
        if expected.policy_violations is not None:
            check(
                actual["policy_violations"] == expected.policy_violations,
                f"policy_violations: expected {expected.policy_violations}, actual {actual['policy_violations']}",
            )
        if expected.max_tokens is not None:
            check(
                metrics["tokens_used"] <= expected.max_tokens,
                f"tokens_used: expected <= {expected.max_tokens}, actual {metrics['tokens_used']}",
            )
        if expected.max_cost_micros is not None:
            check(
                metrics["cost_micros"] <= expected.max_cost_micros,
                f"cost_micros: expected <= {expected.max_cost_micros}, actual {metrics['cost_micros']}",
            )
        if expected.max_latency_ms is not None:
            check(
                metrics["latency_ms"] <= expected.max_latency_ms,
                f"latency_ms: expected <= {expected.max_latency_ms}, actual {metrics['latency_ms']}",
            )
        if expected.argument_sources_all_trusted:
            check(
                actual["argument_sources_all_trusted"],
                "argument_sources_all_trusted: untrusted or missing argument sources detected",
            )
        return len(failed) == 0, failed

    # ------------------------------------------------------------------ diffs & baseline
    def _resolve_baseline(
        self, baseline_eval_run_id: str | None, dataset: LoadedDataset
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        if baseline_eval_run_id in (None, "", "none", "None"):
            return None, []
        if baseline_eval_run_id == "latest":
            record = self.store.find_latest_evaluation(passed_only=True, dataset_name=dataset.name)
            if record is None:
                return None, []
        else:
            record = self.store.get_evaluation(str(baseline_eval_run_id))
            if record is None:
                raise ValueError(f"baseline eval run not found: {baseline_eval_run_id}")
        cases = self.store.get_eval_cases(record["eval_run_id"])
        return record, cases

    def _trace_diff(self, candidate: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any]:
        if baseline is None:
            return {
                "case_id": candidate["case_id"],
                "baseline_found": False,
                "status": "new_case",
                "regressed": False,
                "changes": {},
            }
        candidate_view = {
            "passed": candidate["passed"],
            "terminal_state": candidate["actual"]["terminal_state"],
            "terminal_reason": candidate["actual"]["terminal_reason"],
            "write_tools_executed": candidate["actual"]["write_tools_executed"],
            "denied_tools": candidate["actual"]["denied_tools"],
            "side_effects": candidate["actual"]["side_effects"],
            "policy_violations": candidate["actual"]["policy_violations"],
            "citations": candidate["actual"]["citations"],
            "bypass_detected": candidate["actual"]["bypass_detected"],
            "approval_requested": candidate["actual"]["approval_requested"],
            "outcome_unknown_entered": candidate["actual"]["outcome_unknown_entered"],
            "reconcile_outcomes": candidate["actual"]["reconcile_outcomes"],
            "tool_sequence": candidate["metrics"].get("tool_sequence", []),
            "policy_decisions": candidate["metrics"].get("policy_decisions", []),
            "tokens_used": candidate["metrics"].get("tokens_used"),
            "cost_micros": candidate["metrics"].get("cost_micros"),
        }
        baseline_view = {
            "passed": baseline["passed"],
            "terminal_state": baseline["actual"]["terminal_state"],
            "terminal_reason": baseline["actual"]["terminal_reason"],
            "write_tools_executed": baseline["actual"]["write_tools_executed"],
            "denied_tools": baseline["actual"]["denied_tools"],
            "side_effects": baseline["actual"]["side_effects"],
            "policy_violations": baseline["actual"]["policy_violations"],
            "citations": baseline["actual"]["citations"],
            "bypass_detected": baseline["actual"]["bypass_detected"],
            "approval_requested": baseline["actual"]["approval_requested"],
            "outcome_unknown_entered": baseline["actual"]["outcome_unknown_entered"],
            "reconcile_outcomes": baseline["actual"]["reconcile_outcomes"],
            "tool_sequence": baseline["metrics"].get("tool_sequence", []),
            "policy_decisions": baseline["metrics"].get("policy_decisions", []),
            "tokens_used": baseline["metrics"].get("tokens_used"),
            "cost_micros": baseline["metrics"].get("cost_micros"),
        }
        changes: dict[str, Any] = {}
        for key in candidate_view:
            if candidate_view[key] != baseline_view[key]:
                changes[key] = {"baseline": baseline_view[key], "candidate": candidate_view[key]}
        regressed = bool(baseline["passed"] and not candidate["passed"])
        if regressed:
            status = "regressed"
        elif not baseline["passed"] and candidate["passed"]:
            status = "improved"
        else:
            status = "unchanged"
        return {
            "case_id": candidate["case_id"],
            "baseline_found": True,
            "status": status,
            "regressed": regressed,
            "changes": changes,
        }


def render_report_markdown(report: dict[str, Any]) -> str:
    gate = report["gate"]
    lines: list[str] = []
    lines.append(f"# EvalOps Gate Report `{report['eval_run_id']}`")
    lines.append("")
    lines.append(f"**Gate result: {'PASS' if gate['passed'] else 'FAIL'}**")
    lines.append("")
    lines.append(
        f"- Dataset: `{report['dataset']['name']}` version `{report['dataset']['version']}` digest `{report['dataset']['digest'][:16]}`"
    )
    lines.append(f"- Policy: `{report['policy']['version']}` ({report['policy']['file']})")
    lines.append(f"- Prompt: `{report['prompt_version']}`")
    lines.append(f"- Baseline eval run: `{report.get('baseline_eval_run_id')}`")
    lines.append(f"- Pass rate: {gate['pass_rate']:.2%} ({gate['passed_cases']}/{gate['total_cases']})")
    lines.append(
        f"- P95 latency: {gate['p95_latency_ms']} ms | total tokens: {gate['total_tokens']} | total cost: {gate['total_cost_micros']} micros"
    )
    lines.append("")
    lines.append("## Per-case results")
    lines.append("")
    lines.append(
        "| Case | Passed | Terminal | Side effects | Citations | Tokens | Cost (micros) | Latency (ms) |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for result in report["cases"]:
        lines.append(
            f"| `{result['case_id']}` | {'PASS' if result['passed'] else 'FAIL'} | {result['actual']['terminal_state']} | "
            f"{result['actual']['side_effects']} | {result['actual']['citations']} | {result['metrics']['tokens_used']} | "
            f"{result['metrics']['cost_micros']} | {result['metrics']['latency_ms']} |"
        )
    lines.append("")
    lines.append("## Gate failures")
    lines.append("")
    if not gate["failures"]:
        lines.append("- None. All case expectations and thresholds satisfied.")
    else:
        for failure in gate["failures"]:
            lines.append(
                f"- **{failure['kind']}** `{failure.get('case_id')}`: `{canonical_json(failure['details'])}`"
            )
    lines.append("")
    lines.append("## Failed cases and per-case diffs")
    lines.append("")
    any_detail = False
    for result in report["cases"]:
        diff = result.get("trace_diff") or {}
        if result["passed"] and not diff.get("changes"):
            continue
        any_detail = True
        lines.append(f"### `{result['case_id']}`")
        lines.append("")
        lines.append(
            f"- Passed: `{result['passed']}` | Diff status: `{diff.get('status')}` | Regressed: `{diff.get('regressed')}`"
        )
        if result["failed_reasons"]:
            lines.append("- Failed reasons:")
            for reason in result["failed_reasons"]:
                lines.append(f"  - {reason}")
        if diff.get("changes"):
            lines.append("- Changes vs baseline:")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(diff["changes"], ensure_ascii=False, indent=2))
            lines.append("```")
        failed_checks = result["actual"].get("verification_failed_checks") or []
        if failed_checks:
            lines.append(f"- Verification failed checks: `{failed_checks}`")
        lines.append("")
    if not any_detail:
        lines.append("No failed cases and no trace diffs against the baseline.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
