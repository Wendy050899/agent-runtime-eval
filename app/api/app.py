from __future__ import annotations

import math
import time
import uuid
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app import __version__
from app.api.auth import ApiAuthenticator, Principal, extract_api_key
from app.api.rate_limit import TokenBucketRateLimiter
from app.api.schemas import ApprovalDecisionRequest, EvalRunRequest, RunCreateRequest
from app.config import Settings
from app.domain.enums import ApprovalStatus, RunState, is_terminal
from app.domain.errors import AgentRuntimeError, ApprovalNotFound, RunNotFound
from app.eval.runner import EvalRunner
from app.observability import compute_metrics, record_http_request, render_prometheus_metrics
from app.runtime.engine import RuntimeEngine
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.store import RuntimeStore, create_store


class ApiError(BaseModel):
    detail: str


def _run_summary(store: RuntimeStore, run_id: str) -> dict[str, Any]:
    cp = store.get_run(run_id)
    pending_approval = None
    if cp.pending_approval_id:
        try:
            pending_approval = store.get_approval(cp.pending_approval_id).model_dump(mode="json")
        except ApprovalNotFound:
            pending_approval = None
    latency_ms = (
        round((cp.finished_at - cp.started_at) * 1000.0, 3)
        if cp.finished_at is not None and cp.started_at
        else None
    )
    summary: dict[str, Any] = {
        "run_id": cp.run_id,
        "state": cp.state,
        "terminal": is_terminal(RunState(cp.state)),
        "terminal_reason": cp.terminal_reason,
        "version": cp.version,
        "user_message": cp.user_message,
        "policy_version": cp.policy_version,
        "prompt_version": cp.prompt_version,
        "budget": cp.budget.model_dump(mode="json"),
        "usage": cp.usage.model_dump(mode="json"),
        "latency_ms": latency_ms,
        "pending_action": cp.pending_action.model_dump(mode="json") if cp.pending_action else None,
        "pending_approval": pending_approval,
        "observations": [o.model_dump(mode="json") for o in cp.observations],
        "citations": cp.citations,
        "verification": cp.verification.model_dump(mode="json") if cp.verification else None,
        "result": cp.result,
        "side_effects": store.side_effects_for_run(cp.run_id),
        "outcome_unknown_entered": cp.outcome_unknown_entered,
        "created_at": cp.created_at,
        "updated_at": cp.updated_at,
    }
    if pending_approval is not None:
        summary["approval_id"] = pending_approval["approval_id"]
    return summary


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return str(path) if path else "unmatched"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    store = create_store(settings)
    ensure_seeded(store, settings)
    engine: RuntimeEngine = build_engine(settings, store=store)
    eval_runner = EvalRunner(settings, store)

    app = FastAPI(
        title="agent-runtime-eval",
        version=__version__,
        description="Trustworthy agent runtime, permission audit and EvalOps gate for refund/ticket operations.",
    )
    auth = ApiAuthenticator(settings)
    rate_limiter = TokenBucketRateLimiter(settings.api_rate_limit_per_minute)
    app.state.settings = settings
    app.state.store = store
    app.state.engine = engine
    app.state.eval_runner = eval_runner
    app.state.auth = auth
    app.state.rate_limiter = rate_limiter
    can_view = auth.require("viewer", "operator", "approver")
    can_operate = auth.require("operator")
    can_approve = auth.require("approver")
    can_admin = auth.require("admin")

    @app.exception_handler(RunNotFound)
    async def _run_not_found(_request: Any, exc: RunNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ApprovalNotFound)
    async def _approval_not_found(_request: Any, exc: ApprovalNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(AgentRuntimeError)
    async def _runtime_error(_request: Any, exc: AgentRuntimeError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "llm_mode": settings.llm_mode,
            "llm_model": engine.planner.llm.model,
            "policy_version": engine.policy.version,
            "prompt_version": engine.planner.prompt_version,
            "database_backend": settings.database_backend,
            "db_path": str(settings.db_path) if settings.database_backend == "sqlite" else "postgresql",
            "seeded": store.is_seeded(),
            "orders": len(store.list_orders()),
        }

    @app.get("/")
    def root() -> dict[str, Any]:
        return {
            "service": "agent-runtime-eval",
            "version": __version__,
            "docs": "/docs",
            "endpoints": [
                "/health",
                "/runs",
                "/runs/{run_id}",
                "/runs/{run_id}/trace",
                "/runs/{run_id}/approvals/{approval_id}/decision",
                "/runs/{run_id}/resume",
                "/runs/{run_id}/cancel",
                "/runs/{run_id}/audit/verify",
                "/evals",
                "/metrics",
                "/metrics/prometheus",
            ],
        }

    @app.post("/runs", status_code=201)
    def create_run(
        body: RunCreateRequest, _principal: Principal = Depends(can_operate)
    ) -> dict[str, Any]:
        cp = engine.run_request(body.to_domain())
        return _run_summary(store, cp.run_id)

    @app.get("/runs")
    def list_runs(
        limit: int = Query(default=50, ge=1, le=500),
        _principal: Principal = Depends(can_view),
    ) -> dict[str, Any]:
        return {"runs": store.list_runs(limit=limit)}

    @app.get("/runs/{run_id}")
    def get_run(run_id: str, _principal: Principal = Depends(can_view)) -> dict[str, Any]:
        return _run_summary(store, run_id)

    @app.get("/runs/{run_id}/trace")
    def get_trace(run_id: str, _principal: Principal = Depends(can_view)) -> dict[str, Any]:
        return store.export_trace(run_id)

    @app.get("/runs/{run_id}/audit/verify")
    def verify_audit(run_id: str, _principal: Principal = Depends(can_view)) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "audit_chain": store.verify_audit_chain(run_id),
            "trace_chain": store.verify_trace_chain(run_id),
        }

    @app.post("/runs/{run_id}/approvals/{approval_id}/decision")
    def decide_approval(
        run_id: str,
        approval_id: str,
        body: ApprovalDecisionRequest,
        principal: Principal = Depends(can_approve),
    ) -> dict[str, Any]:
        decision = ApprovalStatus.APPROVED if body.decision == "approve" else ApprovalStatus.REJECTED
        record = engine.decide_approval(
            run_id=run_id,
            approval_id=approval_id,
            decision=decision,
            approver=principal.name,
            note=body.note,
        )
        return {"approval": record.model_dump(mode="json"), "run": _run_summary(store, run_id)}

    @app.post("/runs/{run_id}/resume")
    def resume_run(run_id: str, _principal: Principal = Depends(can_operate)) -> dict[str, Any]:
        cp = engine.resume(run_id)
        return _run_summary(store, cp.run_id)

    @app.post("/runs/{run_id}/cancel")
    def cancel_run(
        run_id: str,
        actor: str = "api_user",
        _principal: Principal = Depends(can_operate),
    ) -> dict[str, Any]:
        cp = engine.cancel(run_id, actor=actor)
        return _run_summary(store, cp.run_id)

    @app.post("/evals", status_code=201)
    def run_eval(body: EvalRunRequest, _principal: Principal = Depends(can_admin)) -> dict[str, Any]:
        report = eval_runner.run(
            body.dataset,
            policy_file=body.policy_file,
            prompt_version=body.prompt_version,
            baseline_eval_run_id=body.baseline,
            out_dir=body.out_dir,
        )
        return {
            "eval_run_id": report["eval_run_id"],
            "gate": report["gate"],
            "dataset": report["dataset"],
            "policy": report["policy"],
            "prompt_version": report["prompt_version"],
            "baseline_eval_run_id": report["baseline_eval_run_id"],
            "report_path": report["report_path"],
            "report_md_path": report["report_md_path"],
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
        }

    @app.get("/evals")
    def list_evals(
        limit: int = Query(default=20, ge=1, le=200),
        _principal: Principal = Depends(can_view),
    ) -> dict[str, Any]:
        rows = store.list_evaluations(limit=limit)
        return {"evaluations": [{k: v for k, v in row.items() if k != "report"} for row in rows]}

    @app.get("/evals/{eval_run_id}")
    def get_eval(eval_run_id: str, _principal: Principal = Depends(can_view)) -> dict[str, Any]:
        record = store.get_evaluation(eval_run_id)
        if record is None:
            return JSONResponse(status_code=404, content={"detail": f"eval run not found: {eval_run_id}"})  # type: ignore[return-value]
        cases = store.get_eval_cases(eval_run_id)
        return {
            "evaluation": {k: v for k, v in record.items() if k != "report"},
            "cases": [
                {
                    "case_id": c["case_id"],
                    "passed": c["passed"],
                    "expected": c["expected"],
                    "actual": c["actual"],
                    "metrics": c["metrics"],
                    "trace_diff": c["trace_diff"],
                    "db_path": c["db_path"],
                }
                for c in cases
            ],
        }

    @app.get("/metrics")
    def metrics(_principal: Principal = Depends(can_view)) -> dict[str, Any]:
        payload = compute_metrics(store)
        payload["generated_at_epoch"] = time.time()
        return payload

    @app.get("/metrics/prometheus")
    def metrics_prometheus(_principal: Principal = Depends(can_view)) -> Response:
        return Response(
            content=render_prometheus_metrics(store),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.middleware("http")
    async def trace_context(request: Request, call_next: Any) -> Response:
        trace_id = request.headers.get("X-Trace-ID") or uuid.uuid4().hex
        security_headers = {
            "X-Trace-ID": trace_id,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        }
        if settings.api_rate_limit_per_minute > 0 and request.url.path != "/health":
            api_key = extract_api_key(
                request.headers.get("X-API-Key"), request.headers.get("Authorization")
            )
            client_host = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.allow(api_key or f"ip:{client_host}")
            if not allowed:
                wait_seconds = max(1, math.ceil(retry_after))
                record_http_request(request.method, "rate_limited", 429, 0.0)
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": "rate limit exceeded",
                        "retry_after_seconds": wait_seconds,
                    },
                    headers={**security_headers, "Retry-After": str(wait_seconds)},
                )
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            record_http_request(
                request.method, _route_template(request), 500, time.perf_counter() - started
            )
            raise
        record_http_request(
            request.method,
            _route_template(request),
            response.status_code,
            time.perf_counter() - started,
        )
        for name, value in security_headers.items():
            response.headers.setdefault(name, value)
        return response

    return app


def __getattr__(name: str) -> Any:
    """Create the module-level ASGI app lazily for ``uvicorn app.api.app:app``."""
    if name == "app":
        return create_app()
    raise AttributeError(name)


__all__ = ["create_app"]
