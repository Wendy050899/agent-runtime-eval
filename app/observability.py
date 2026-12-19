from __future__ import annotations

import math
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from app import __version__
from app.domain.enums import RunState
from app.runtime.store import RuntimeStore


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def compute_metrics(store: RuntimeStore) -> dict[str, Any]:
    """Runtime and eval metrics: P95 latency, failure rate, token/cost per run and per eval case."""
    cps = store.all_run_checkpoints()
    total_runs = len(cps)
    by_state: dict[str, int] = {}
    latencies: list[float] = []
    total_tokens = 0
    total_cost = 0
    completed = 0
    failed = 0
    cancelled = 0
    for cp in cps:
        by_state[cp.state] = by_state.get(cp.state, 0) + 1
        total_tokens += cp.usage.tokens_used
        total_cost += cp.usage.cost_micros
        if cp.state == RunState.COMPLETED.value:
            completed += 1
        elif cp.state == RunState.FAILED.value:
            failed += 1
        elif cp.state == RunState.CANCELLED.value:
            cancelled += 1
        if cp.finished_at is not None and cp.started_at:
            latencies.append((cp.finished_at - cp.started_at) * 1000.0)
    decided = completed + failed
    evals = store.list_evaluations(limit=1000)
    latest_eval = store.find_latest_evaluation()
    latest_cases: list[dict[str, Any]] = []
    if latest_eval is not None:
        latest_cases = store.get_eval_cases(latest_eval["eval_run_id"])
    case_tokens = [int(c["metrics"]["tokens_used"]) for c in latest_cases]
    case_costs = [int(c["metrics"]["cost_micros"]) for c in latest_cases]
    return {
        "runs": {
            "total": total_runs,
            "by_state": by_state,
            "completed": completed,
            "failed": failed,
            "cancelled": cancelled,
            "failure_rate": round(failed / decided, 4) if decided else 0.0,
            "p95_latency_ms": round(p95(latencies), 3),
            "total_tokens": total_tokens,
            "total_cost_micros": total_cost,
            "avg_cost_micros_per_run": round(total_cost / total_runs, 2) if total_runs else 0.0,
        },
        "evals": {
            "total_evaluations": len(evals),
            "passed_evaluations": sum(1 for e in evals if e["gate_passed"]),
            "latest_eval_run_id": latest_eval["eval_run_id"] if latest_eval else None,
            "latest_gate_passed": latest_eval["gate_passed"] if latest_eval else None,
            "latest_pass_rate": latest_eval["pass_rate"] if latest_eval else None,
            "latest_p95_case_latency_ms": round(
                p95([float(c["metrics"]["latency_ms"]) for c in latest_cases]), 3
            )
            if latest_cases
            else 0.0,
            "latest_avg_tokens_per_case": round(sum(case_tokens) / len(case_tokens), 2)
            if case_tokens
            else 0.0,
            "latest_avg_cost_micros_per_case": round(sum(case_costs) / len(case_costs), 2)
            if case_costs
            else 0.0,
            "latest_case_count": len(latest_cases),
        },
    }


_METRICS_REGISTRY = CollectorRegistry()
_BUILD_INFO = Gauge(
    "agent_runtime_build_info",
    "Build information for agent-runtime-eval",
    ["version"],
    registry=_METRICS_REGISTRY,
)
_HTTP_REQUESTS = Counter(
    "agent_runtime_http_requests_total",
    "HTTP requests handled by the API process",
    ["method", "path", "status"],
    registry=_METRICS_REGISTRY,
)
_HTTP_LATENCY = Histogram(
    "agent_runtime_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=_METRICS_REGISTRY,
)
_SNAPSHOT_GAUGES = {
    "agent_runtime_runs_total": (Gauge("agent_runtime_runs_total", "Total runs persisted", registry=_METRICS_REGISTRY)),
    "agent_runtime_runs_completed": (Gauge("agent_runtime_runs_completed", "Completed runs", registry=_METRICS_REGISTRY)),
    "agent_runtime_runs_failed": (Gauge("agent_runtime_runs_failed", "Failed runs", registry=_METRICS_REGISTRY)),
    "agent_runtime_runs_cancelled": (Gauge("agent_runtime_runs_cancelled", "Cancelled runs", registry=_METRICS_REGISTRY)),
    "agent_runtime_failure_rate": (Gauge("agent_runtime_failure_rate", "Failure rate over completed + failed runs", registry=_METRICS_REGISTRY)),
    "agent_runtime_p95_latency_ms": (Gauge("agent_runtime_p95_latency_ms", "P95 run latency in milliseconds", registry=_METRICS_REGISTRY)),
    "agent_runtime_tokens_total": (Gauge("agent_runtime_tokens_total", "Total LLM tokens used", registry=_METRICS_REGISTRY)),
    "agent_runtime_cost_micros_total": (Gauge("agent_runtime_cost_micros_total", "Total LLM cost in micros", registry=_METRICS_REGISTRY)),
    "agent_runtime_evaluations_total": (Gauge("agent_runtime_evaluations_total", "Total eval runs", registry=_METRICS_REGISTRY)),
    "agent_runtime_evaluations_passed": (Gauge("agent_runtime_evaluations_passed", "Eval runs whose gate passed", registry=_METRICS_REGISTRY)),
    "agent_runtime_eval_latest_pass_rate": (Gauge("agent_runtime_eval_latest_pass_rate", "Latest eval pass rate, or -1 when no eval exists", registry=_METRICS_REGISTRY)),
    "agent_runtime_eval_latest_gate_passed": (Gauge("agent_runtime_eval_latest_gate_passed", "Latest eval gate (1 passed, 0 failed, -1 no eval)", registry=_METRICS_REGISTRY)),
}


def record_http_request(method: str, path: str, status: int, duration_seconds: float) -> None:
    """Record one HTTP request; path must be a route template (bounded cardinality)."""
    safe_path = path or "unmatched"
    _HTTP_REQUESTS.labels(method=method, path=safe_path, status=str(status)).inc()
    _HTTP_LATENCY.labels(method=method, path=safe_path).observe(max(0.0, duration_seconds))


def render_prometheus_metrics(store: RuntimeStore) -> bytes:
    """Render a Prometheus text exposition snapshot from the current runtime/eval store."""
    payload = compute_metrics(store)
    runs = payload["runs"]
    evals = payload["evals"]
    _BUILD_INFO.labels(version=__version__).set(1)
    values = {
        "agent_runtime_runs_total": float(runs["total"]),
        "agent_runtime_runs_completed": float(runs["completed"]),
        "agent_runtime_runs_failed": float(runs["failed"]),
        "agent_runtime_runs_cancelled": float(runs["cancelled"]),
        "agent_runtime_failure_rate": float(runs["failure_rate"]),
        "agent_runtime_p95_latency_ms": float(runs["p95_latency_ms"]),
        "agent_runtime_tokens_total": float(runs["total_tokens"]),
        "agent_runtime_cost_micros_total": float(runs["total_cost_micros"]),
        "agent_runtime_evaluations_total": float(evals["total_evaluations"]),
        "agent_runtime_evaluations_passed": float(evals["passed_evaluations"]),
        "agent_runtime_eval_latest_pass_rate": (
            float(evals["latest_pass_rate"]) if evals["latest_pass_rate"] is not None else -1.0
        ),
        "agent_runtime_eval_latest_gate_passed": (
            (1.0 if evals["latest_gate_passed"] else 0.0) if evals["latest_gate_passed"] is not None else -1.0
        ),
    }
    for name, value in values.items():
        _SNAPSHOT_GAUGES[name].set(value)
    return generate_latest(_METRICS_REGISTRY)
